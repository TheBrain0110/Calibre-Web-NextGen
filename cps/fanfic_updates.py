# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
"""Classic admin page for FanFicFare update runs."""

from flask import Blueprint
from flask_babel import gettext as _

from .admin import admin_required
from .render_template import render_title_template
from .usermanagement import login_required_if_no_ano

fanfic_updates = Blueprint('fanfic_updates', __name__)


@fanfic_updates.route('/fanfic-updates')
@login_required_if_no_ano
@admin_required
def fanfic_updates_page():
    return render_title_template(
        'fanfic_updates.html',
        title=_('Fanfic Updates'),
        page='fanfic_updates',
    )
