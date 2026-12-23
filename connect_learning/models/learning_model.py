# -*- coding: utf-8 -*-
"""Versions of a classifier, how they are trained and which one is used."""
import base64
import hashlib
import logging

import numpy as np

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError

from ..learning import cnn, features, linear, metrics, store, synth, window

_logger = logging.getLogger(__name__)

MANAGER = 'connect_learning.group_learning_manager'
VALID_SEED = 80001
TEST_SEED = 90001
THRESHOLDS = (0.95, 0.9, 0.8, 0.7, 0.6, 0.5, 0.4, 0.3, 0.2, 0.1)
# Recall kept above the rule's when the cut-off is chosen, where the version
# can reach it, so a small validation set does not pick a cut-off too high.
THRESHOLD_MARGIN = 0.05
OWN_SHARE = 0.3
HUMAN_ORIGINS = ('feedback', 'review_confirmed')
# What training, evaluation and promotion alone write.
GATED_FIELDS = frozenset((
    'state', 'version', 'threshold', 'weights', 'checksum', 'metrics', 'recall', 'precision', 'f1',
    'rule_recall', 'rule_precision', 'union_recall', 'union_precision', 'feature_version',
    'generator_version', 'dataset_hash', 'sample_counts', 'data_scope', 'promoted_at',
    'promoted_by', 'promotion_note'))
# What a person sets while a version is a draft.
DRAFT_FIELDS = frozenset(('kind', 'company_id', 'hyperparameters'))
DEFAULT_HYPER = {'synthetic': 2500, 'valid': 1200, 'test': 800, 'epochs': 12}


class LearningModel(models.Model):
    _name = 'connect.learning.model'
    _description = 'Connect classifier version'
    _inherit = ['mail.thread']
    _order = 'kind, version desc'

    name = fields.Char(compute='_compute_name', store=True, help='Kind and version number.')
    kind = fields.Selection(
        [('card_cnn', 'Card data (convolutional)'), ('card_linear', 'Card data (linear)'),
         ('kmeans', 'Call clusters')],
        required=True, default='card_cnn', help='What the classifier does and how.')
    version = fields.Integer(required=True, readonly=True, help='Counted per kind and company.')
    state = fields.Selection(
        [('draft', 'Draft'), ('training', 'Training'), ('trained', 'Trained'),
         ('promoted', 'In use'), ('retired', 'Retired'), ('failed', 'Failed')],
        default='draft', required=True, readonly=True, tracking=True,
        help='Only the version in use takes part in redaction.')
    parent_id = fields.Many2one(
        'connect.learning.model', readonly=True,
        help='Version whose weights this one starts from.')
    hyperparameters = fields.Json(help='Training settings.')
    seed = fields.Integer(default=1, help='Random seed. The same seed, data and code give the same weights.')
    feature_version = fields.Char(readonly=True, help='How transcripts were turned into arrays.')
    generator_version = fields.Char(readonly=True, help='Version of the synthetic call generator.')
    dataset_hash = fields.Char(readonly=True, help='Digest of the training data.')
    sample_counts = fields.Json(readonly=True, help='Training examples by origin and split.')
    data_scope = fields.Selection(
        [('synthetic', 'Synthetic calls only'), ('own', 'Synthetic and own calls')],
        readonly=True, help='Which calls the version learned from.')
    weights = fields.Binary(
        attachment=True, readonly=True, copy=False, groups=MANAGER,
        help='The trained arrays.')
    checksum = fields.Char(readonly=True, help='Digest of the trained arrays.')
    threshold = fields.Float(readonly=True, digits=(4, 3), help='Probability from which a word is masked.')
    metrics = fields.Json(readonly=True, help='Full evaluation and gate results.')
    recall = fields.Float(readonly=True, digits=(4, 4), help='Share of labelled card spans this version covers.')
    precision = fields.Float(readonly=True, digits=(4, 4), help='Share of words it flags that are card data.')
    f1 = fields.Float('F1', readonly=True, digits=(4, 4), help='Harmonic mean of recall and precision.')
    rule_recall = fields.Float(readonly=True, digits=(4, 4), help='Recall of the rule detector on the same calls.')
    rule_precision = fields.Float(readonly=True, digits=(4, 4), help='Precision of the rule detector on the same calls.')
    union_recall = fields.Float(readonly=True, digits=(4, 4), help='Recall of the rules and this version together.')
    union_precision = fields.Float(readonly=True, digits=(4, 4), help='Precision of the rules and this version together.')
    promoted_at = fields.Datetime(readonly=True, copy=False, help='When it was put in use.')
    promoted_by = fields.Many2one('res.users', readonly=True, copy=False, help='Who put it in use.')
    promotion_note = fields.Char(readonly=True, copy=False, help='Outcome of the last gate check.')
    company_id = fields.Many2one(
        'res.company', required=True, default=lambda self: self.env.company,
        help='The company whose calls this version works on.')

    _one_promoted = models.UniqueIndex(
        "(kind, company_id) WHERE state = 'promoted'",
        'Only one version of a kind can be in use per company.')

    @api.depends('kind', 'version')
    def _compute_name(self):
        for model in self:
            model.name = '%s.%s' % (model.kind, model.version)

    # -- settings ------------------------------------------------------------

    @api.model
    def _setting(self, name, default):
        return self.env['ir.config_parameter'].sudo().get_param('connect_learning.%s' % name, default)

    @api.model
    def _flag(self, name, default=False):
        return self._setting(name, str(default)) == 'True'

    def _check_manager(self):
        if not (self.env.su or self.env.user.has_group(MANAGER)):
            raise AccessError(_('Only a learning manager can do this.'))

    @api.model
    def _create_version(self, kind, hyper=None, parent=None):
        latest = self.sudo().search(
            [('kind', '=', kind), ('company_id', '=', self.env.company.id)],
            order='version desc', limit=1)
        return self.create({
            'kind': kind, 'version': latest.version + 1,
            'parent_id': parent.id if parent else False,
            'hyperparameters': hyper or {},
        })

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if not vals.get('version'):
                latest = self.sudo().search(
                    [('kind', '=', vals.get('kind', 'card_cnn')),
                     ('company_id', '=', vals.get('company_id', self.env.company.id))],
                    order='version desc', limit=1)
                vals['version'] = latest.version + 1
        records = super().create(vals_list)
        # Read back, so a value a context default supplies is refused too.
        if not self.env.su and records.sudo().filtered(
                lambda m: m.state != 'draft' or m.weights or m.checksum or m.threshold
                or m.metrics or m.promoted_at):
            raise AccessError(_('A new version starts as an untrained draft.'))
        return records

    def write(self, vals):
        if not self.env.su and (
                GATED_FIELDS.intersection(vals)
                or (DRAFT_FIELDS.intersection(vals)
                    and any(model.state != 'draft' for model in self))):
            raise AccessError(_(
                'A version changes only through training, evaluation and promotion.'))
        return super().write(vals)

    def _hyper(self):
        return dict(DEFAULT_HYPER, **(self.hyperparameters or {}))

    def _check_classifier(self):
        if 'kmeans' in self.mapped('kind'):
            raise UserError(_('Call clusters are made by a clustering run, not trained or put in use.'))

    # -- data ----------------------------------------------------------------

    def _own_examples(self, split, origins=('rule',) + HUMAN_ORIGINS):
        """Stored own-data examples; none while consent is off."""
        if not self._flag('train_on_own_data'):
            return []
        records = self.env['connect.learning.example'].sudo().search([
            ('split', '=', split), ('origin', 'in', list(origins)),
            ('feature_version', '=', features.FEATURE_VERSION),
            ('company_id', '=', self.company_id.id)], order='id')
        # A text a person has judged replaces the rule labels taken from it.
        judged = {
            (example.source_model, example.source_id, example.field)
            for example in records.sudo().search([('origin', '=', 'review_confirmed')])}
        records = records.filtered(lambda e: e.origin != 'rule' or (
            e.source_model, e.source_id, e.field) not in judged)
        return records._load()

    def _training_data(self):
        hyper = self._hyper()
        made = synth.examples(hyper['synthetic'], self.seed)
        own = self._own_examples('train')
        repeat = 0
        if own:
            share = OWN_SHARE / (1 - OWN_SHARE)
            repeat = max(1, min(5, int(share * len(made) / len(own))))
        valid = synth.examples(hyper['valid'], VALID_SEED) + self._own_examples('valid', HUMAN_ORIGINS)
        counts = {'synthetic': len(made), 'own': len(own), 'own_repeat': repeat, 'valid': len(valid)}
        return made + own * repeat, valid, counts

    def _test_set(self):
        """Held out synthetic calls and human-checked calls of the test split."""
        return (synth.examples(self._hyper()['test'], TEST_SEED)
                + self._own_examples('test', HUMAN_ORIGINS))

    # -- training ------------------------------------------------------------

    def action_train(self):
        self._check_manager()
        self._check_classifier()
        for model in self:
            if model.state not in ('draft', 'failed', 'trained'):
                raise UserError(_('Only a version that is not in use or retired can be trained.'))
            run = self.env['connect.learning.run'].sudo().create({
                'kind': 'finetune' if model.parent_id else 'train',
                'model_id': model.id, 'company_id': model.company_id.id})
            model.sudo().state = 'training'
            run._enqueue()
        return True

    def _network(self):
        arrays = store.load(base64.b64decode(self.sudo().with_context(bin_size=False).weights))
        if store.checksum(arrays) != self.checksum:
            raise ValueError('weights do not match their checksum')
        head = self.hyperparameters.get('head', 'softmax') if self.hyperparameters else 'softmax'
        if self.kind == 'card_linear':
            head = 'hinge'
        return linear.network(self.kind, arrays, head)

    def _train(self):
        """Train, pick the threshold, store the weights and evaluate."""
        self.ensure_one()
        hyper = self._hyper()
        train, valid, counts = self._training_data()
        rng = np.random.default_rng(self.seed)
        if self.parent_id:
            network = self.parent_id._network()
            hyper.setdefault('lr', 1e-3)
        elif self.kind == 'card_linear':
            network = linear.Linear.create(rng)
            hyper.setdefault('lr', 0.03)
            hyper.setdefault('decay', 1e-5)
        else:
            network = cnn.CNN.create(rng, head=hyper.get('head', 'softmax'))
        history = cnn.fit(network, train, valid, {
            key: hyper[key] for key in cnn.DEFAULTS if key in hyper and key != 'head'}, rng)
        digest = hashlib.sha256()
        for example in train:
            digest.update(store.checksum(
                {'ids': example.ids, 'side': example.side, 'labels': example.labels}).encode())
        self.sudo().write({
            'weights': base64.b64encode(store.dump(network.params)),
            'checksum': store.checksum(network.params),
            'threshold': self._pick_threshold(network, valid),
            'state': 'trained',
            'feature_version': features.FEATURE_VERSION,
            'generator_version': synth.GENERATOR_VERSION,
            'dataset_hash': digest.hexdigest(),
            'sample_counts': counts,
            'data_scope': 'own' if counts['own'] else 'synthetic',
            'metrics': {'history': history},
        })
        self._evaluate()

    def _pick_threshold(self, network, examples):
        """The highest cut-off that keeps every kind's recall clear of the rule's."""
        probs = [network.probs(example) for example in examples]
        floor = metrics.score(examples, [example.rule for example in examples])
        results = [
            metrics.score(examples, [window.classify(p, threshold) for p in probs])
            for threshold in THRESHOLDS]
        best = results[-1]['kinds']
        floor['kinds'] = {
            kind: dict(value, recall=max(value['recall'], min(
                value['recall'] + THRESHOLD_MARGIN, best[kind]['recall'])))
            for kind, value in floor['kinds'].items()}
        for threshold, result in zip(THRESHOLDS, results):
            if metrics.recall_at_least(result, floor):
                return threshold
        return THRESHOLDS[-1]

    def _predict(self, examples):
        network = self._network()
        return [window.classify(network.probs(example), self.threshold) for example in examples]

    def _measure(self, examples):
        """Model, rule and union scores on ``examples``."""
        predicted = self._predict(examples)
        return {
            'model': metrics.score(examples, predicted),
            'rule': metrics.score(examples, [example.rule for example in examples]),
            'union': metrics.score(examples, [
                metrics.union(example.rule, guess) for example, guess in zip(examples, predicted)]),
        }

    def _evaluate(self):
        self.ensure_one()
        result = self._measure(self._test_set())
        self.sudo().write({
            'metrics': dict(self.metrics or {}, test=result),
            'recall': result['model']['recall'],
            'precision': result['model']['precision'],
            'f1': result['model']['f1'],
            'rule_recall': result['rule']['recall'],
            'rule_precision': result['rule']['precision'],
            'union_recall': result['union']['recall'],
            'union_precision': result['union']['precision'],
        })
        return result

    def action_evaluate(self):
        self._check_manager()
        self._check_classifier()
        for model in self:
            if not model.sudo().weights:
                raise UserError(_('Train the version first.'))
            model._evaluate()
        return True

    # -- promotion -----------------------------------------------------------

    def _promotion_gate(self):
        """``(reasons to refuse, numbers)``; no reason means it may be used."""
        self.ensure_one()
        examples = self._test_set()
        result = self._measure(examples)
        model, rule, union = result['model'], result['rule'], result['union']
        reasons = []
        minimum = int(self._setting('min_test_spans', 100))
        floor = float(self._setting('precision_floor', 0.9))
        if model['spans'] < minimum:
            reasons.append(_('%(found)s card spans in the test set, %(needed)s are needed.',
                             found=model['spans'], needed=minimum))
        if not metrics.recall_at_least(model, rule):
            reasons.append(_('Recall is below the rule detector for at least one kind.'))
        incumbent = self.sudo().search([
            ('kind', '=', self.kind), ('company_id', '=', self.company_id.id),
            ('state', '=', 'promoted'), ('id', '!=', self.id)], limit=1)
        numbers = dict(result, minimum_spans=minimum, precision_floor=floor)
        if incumbent:
            current = incumbent._measure(examples)['model']
            numbers['incumbent'] = current
            if (not metrics.recall_at_least(model, current)
                    or model['recall'] < current['recall'] - 1e-9):
                reasons.append(_('Recall is below the version in use, %s.', incumbent.name))
        if union['precision'] < floor:
            reasons.append(_('Precision with the rules is %(found).3f, below the floor of %(floor).3f.',
                             found=union['precision'], floor=floor))
        return reasons, numbers

    def _promote(self, note=None):
        """Put the version in use if it passes the gate."""
        self.ensure_one()
        self._check_classifier()
        if self.state not in ('trained', 'retired'):
            raise UserError(_('Only a trained version can be put in use.'))
        reasons, numbers = self._promotion_gate()
        model, rule, union = numbers['model'], numbers['rule'], numbers['union']
        summary = ('recall %.4f (rule %.4f, union %.4f), precision %.4f (rule %.4f, union %.4f), '
                   '%s card spans, data %s') % (
                       model['recall'], rule['recall'], union['recall'], model['precision'],
                       rule['precision'], union['precision'], model['spans'],
                       (self.dataset_hash or '')[:12])
        self.sudo().metrics = dict(self.metrics or {}, gate=dict(numbers, refused=reasons))
        if reasons:
            self.sudo().promotion_note = ' '.join(reasons)[:500]
            self.sudo().message_post(body=_(
                'Not put in use: %(reasons)s Figures: %(summary)s.',
                reasons=' '.join(reasons), summary=summary))
            return False
        self._swap_in()
        self.sudo().promotion_note = note or summary
        self.sudo().message_post(body=_(
            '%(name)s put in use by %(user)s. Figures: %(summary)s.',
            name=self.name, user=self.env.user.name, summary=summary))
        return True

    def _swap_in(self):
        self.sudo().search([
            ('kind', '=', self.kind), ('company_id', '=', self.company_id.id),
            ('state', '=', 'promoted')]).write({'state': 'retired'})
        self.env.flush_all()
        self.sudo().write({
            'state': 'promoted', 'promoted_at': fields.Datetime.now(),
            'promoted_by': self.env.user.id})

    def action_promote(self):
        self._check_manager()
        refused = self.filtered(lambda model: not model._promote())
        if refused:
            return {
                'type': 'ir.actions.client', 'tag': 'display_notification',
                'params': {'type': 'warning', 'sticky': True,
                           'message': ' '.join(refused.mapped('promotion_note'))},
            }
        return True

    def action_retire(self):
        self._check_manager()
        self.filtered(lambda model: model.state == 'promoted').sudo().write({'state': 'retired'})
        return True

    def action_revert_to_previous(self):
        self._check_manager()
        for model in self.filtered(lambda m: m.state == 'promoted'):
            previous = self.sudo().search([
                ('kind', '=', model.kind), ('company_id', '=', model.company_id.id),
                ('state', '=', 'retired'), ('promoted_at', '!=', False)],
                order='promoted_at desc, version desc', limit=1)
            if not previous:
                raise UserError(_('No earlier version has been in use.'))
            previous._swap_in()
            previous.sudo().message_post(body=_('Put back in use in place of %s.', model.name))
        return True

    # -- fine-tuning ---------------------------------------------------------

    @api.model
    def _cron_finetune(self):
        """Propose a version that learns from the feedback since the last one."""
        if not self._flag('train_on_own_data'):
            return
        for promoted in self.search([('state', '=', 'promoted')]):
            latest = self.search([
                ('kind', '=', promoted.kind), ('company_id', '=', promoted.company_id.id)],
                order='version desc', limit=1)
            if latest.state in ('draft', 'training'):
                continue
            fresh = self.env['connect.learning.example'].sudo().search_count([
                ('origin', 'in', list(HUMAN_ORIGINS)),
                ('company_id', '=', promoted.company_id.id),
                ('create_date', '>', latest.create_date)])
            if fresh < int(self._setting('finetune_min', 20)):
                continue
            proposal = self.with_company(promoted.company_id)._create_version(
                promoted.kind, dict(promoted.hyperparameters or {}),
                parent=promoted)
            proposal.action_train()
