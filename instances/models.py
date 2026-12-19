from CTFd.models import db


class InstanceConfig(db.Model):
    """Which challenges have instances, and what each instance runs (YAML spec)."""

    __tablename__ = "instance_configs"
    challenge_id = db.Column(
        db.Integer, db.ForeignKey("challenges.id", ondelete="CASCADE"), primary_key=True
    )
    spec = db.Column(db.Text, nullable=False)
    enabled = db.Column(db.Boolean, nullable=False, default=True)
