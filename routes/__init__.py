"""Flask Blueprint registration for Home Admin routes."""

from routes.backups import bp as backups_bp
from routes.devices import bp as devices_bp
from routes.diagnostics import bp as diagnostics_bp
from routes.network import bp as network_bp
from routes.overview import bp as overview_bp
from routes.scenarios import bp as scenarios_bp
from routes.television import bp as television_bp


def register_blueprints(flask_app) -> None:
    flask_app.register_blueprint(overview_bp)
    flask_app.register_blueprint(devices_bp)
    flask_app.register_blueprint(network_bp)
    flask_app.register_blueprint(backups_bp)
    flask_app.register_blueprint(television_bp)
    flask_app.register_blueprint(diagnostics_bp)
    flask_app.register_blueprint(scenarios_bp)
