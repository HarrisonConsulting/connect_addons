# -*- coding: utf-8 -*-


def post_init_hook(env):
    """Build the first card data classifier from synthetic calls.

    The job trains it. A learning manager reads the figures and puts it in use.
    """
    Model = env['connect.learning.model']
    if not Model.search_count([('kind', '=', 'card_cnn')]):
        Model._create_version('card_cnn').action_train()
