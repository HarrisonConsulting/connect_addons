# -*- coding: utf-8 -*-


def post_init_hook(env):
    """Build the first card data classifier from synthetic calls.

    The job trains it, and it is promoted only if it passes the gate.
    """
    Model = env['connect.learning.model']
    if not Model.search_count([('kind', '=', 'card_cnn')]):
        Model._create_version('card_cnn', {'promote_on_pass': True}).action_train()
