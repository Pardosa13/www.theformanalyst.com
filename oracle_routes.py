"""The Oracle AI page: what oracle_bot.py has cost, found and got right. Admin only, read only."""
from flask import flash, redirect, render_template, url_for
from flask_login import current_user, login_required

import oracle_store as store


def register_oracle_routes(app):
    @app.route('/oracle')
    @login_required
    def oracle_page():
        if not current_user.is_admin:
            flash('Access denied. Admin privileges required.', 'danger')
            return redirect(url_for('history'))
        from models import OracleMessage, OraclePick
        reports = (OracleMessage.query.filter(OracleMessage.role == 'assistant', OracleMessage.text != '')
                   .order_by(OracleMessage.id.desc()).limit(8).all())
        return render_template(
            'oracle.html', stage=store.stage(), paused=store.paused(), spend=store.spend_summary(),
            record=store.picks_record(), skeptic=store.skeptic_record(), skeptic_words=store.SKEPTIC_WORDS, ideas=store.ideas_summary(), reports=reports,
            picks=OraclePick.query.order_by(OraclePick.id.desc()).limit(40).all(),
            suggestions=store.notes('proposal', limit=20))
