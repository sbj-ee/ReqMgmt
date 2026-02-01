import os
from datetime import datetime, timezone

import pymysql
from flask import (
    Flask,
    abort,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)
from flask_login import (
    LoginManager,
    UserMixin,
    current_user,
    login_required,
    login_user,
    logout_user,
)
from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import check_password_hash, generate_password_hash

from config import config

db = SQLAlchemy()
login_manager = LoginManager()
login_manager.login_view = "login"


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------

class User(UserMixin, db.Model):
    __tablename__ = "users"
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password_hash = db.Column(db.String(256), nullable=False)
    role = db.Column(db.String(20), default="user")
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    requirements = db.relationship("Requirement", backref="author", lazy="dynamic")

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

    @property
    def is_admin(self):
        return self.role == "admin"


class Category(db.Model):
    __tablename__ = "categories"
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), unique=True, nullable=False)
    requirements = db.relationship("Requirement", backref="category_ref", lazy="dynamic")


class Requirement(db.Model):
    __tablename__ = "requirements"
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text)
    category_id = db.Column(db.Integer, db.ForeignKey("categories.id"))
    priority = db.Column(db.String(20), default="Medium")
    status = db.Column(db.String(20), default="Draft")
    author_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(
        db.DateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    PRIORITIES = ["Critical", "High", "Medium", "Low"]
    STATUSES = ["Draft", "Active", "In Review", "Approved", "Deprecated"]


@login_manager.user_loader
def load_user(user_id):
    return db.session.get(User, int(user_id))


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------

DEFAULT_CATEGORIES = [
    "Compliance",
    "Regulatory",
    "Business Rule",
    "Security",
    "Operational",
]


def ensure_database_exists(app):
    """Create the MySQL database if it doesn't exist."""
    uri = app.config.get("SQLALCHEMY_DATABASE_URI", "")
    if "mysql" not in uri:
        return
    from dotenv import load_dotenv
    load_dotenv()
    user = os.environ.get("DB_USER")
    password = os.environ.get("DB_PASSWORD")
    host = os.environ.get("DB_HOST", "localhost")
    db_name = os.environ.get("DB_NAME", "requirements")
    conn = pymysql.connect(host=host, user=user, password=password)
    try:
        with conn.cursor() as cur:
            cur.execute(f"CREATE DATABASE IF NOT EXISTS `{db_name}`")
    finally:
        conn.close()


def seed_categories():
    """Insert default categories if the table is empty."""
    if Category.query.count() == 0:
        for name in DEFAULT_CATEGORIES:
            db.session.add(Category(name=name))
        db.session.commit()


def create_app(config_name=None):
    if config_name is None:
        config_name = os.environ.get("FLASK_CONFIG", "default")

    app = Flask(__name__)
    app.config.from_object(config[config_name])

    db.init_app(app)
    login_manager.init_app(app)

    ensure_database_exists(app)

    with app.app_context():
        db.create_all()
        seed_categories()

    register_routes(app)
    return app


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

ITEMS_PER_PAGE = 20


def register_routes(app):

    # -- Auth ---------------------------------------------------------------

    @app.route("/register", methods=["GET", "POST"])
    def register():
        if request.method == "POST":
            username = request.form["username"].strip()
            email = request.form["email"].strip()
            password = request.form["password"]
            if User.query.filter_by(username=username).first():
                flash("Username already taken.", "danger")
                return redirect(url_for("register"))
            if User.query.filter_by(email=email).first():
                flash("Email already registered.", "danger")
                return redirect(url_for("register"))
            user = User(username=username, email=email)
            user.set_password(password)
            # First user becomes admin
            if User.query.count() == 0:
                user.role = "admin"
            db.session.add(user)
            db.session.commit()
            flash("Registration successful. Please log in.", "success")
            return redirect(url_for("login"))
        return render_template("register.html")

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            username = request.form["username"].strip()
            password = request.form["password"]
            user = User.query.filter_by(username=username).first()
            if user and user.check_password(password):
                login_user(user)
                next_page = request.args.get("next")
                return redirect(next_page or url_for("index"))
            flash("Invalid username or password.", "danger")
        return render_template("login.html")

    @app.route("/logout")
    @login_required
    def logout():
        logout_user()
        flash("Logged out.", "info")
        return redirect(url_for("login"))

    # -- Requirements -------------------------------------------------------

    @app.route("/")
    @login_required
    def index():
        page = request.args.get("page", 1, type=int)
        query = Requirement.query

        # Search
        search = request.args.get("q", "").strip()
        if search:
            query = query.filter(
                db.or_(
                    Requirement.title.ilike(f"%{search}%"),
                    Requirement.description.ilike(f"%{search}%"),
                )
            )

        # Filters
        status = request.args.get("status", "")
        if status:
            query = query.filter_by(status=status)

        category = request.args.get("category", "", type=int)
        if category:
            query = query.filter_by(category_id=category)

        priority = request.args.get("priority", "")
        if priority:
            query = query.filter_by(priority=priority)

        query = query.order_by(Requirement.updated_at.desc())
        pagination = query.paginate(page=page, per_page=ITEMS_PER_PAGE, error_out=False)

        categories = Category.query.order_by(Category.name).all()
        return render_template(
            "requirements.html",
            requirements=pagination.items,
            pagination=pagination,
            categories=categories,
            statuses=Requirement.STATUSES,
            priorities=Requirement.PRIORITIES,
            filters={
                "q": search,
                "status": status,
                "category": category,
                "priority": priority,
            },
        )

    @app.route("/requirement/new", methods=["GET", "POST"])
    @login_required
    def requirement_new():
        if request.method == "POST":
            req = Requirement(
                title=request.form["title"].strip(),
                description=request.form["description"].strip(),
                category_id=request.form.get("category_id", type=int),
                priority=request.form["priority"],
                status=request.form["status"],
                author_id=current_user.id,
            )
            db.session.add(req)
            db.session.commit()
            flash("Requirement created.", "success")
            return redirect(url_for("requirement_view", id=req.id))

        categories = Category.query.order_by(Category.name).all()
        return render_template(
            "requirement_form.html",
            requirement=None,
            categories=categories,
            statuses=Requirement.STATUSES,
            priorities=Requirement.PRIORITIES,
        )

    @app.route("/requirement/<int:id>")
    @login_required
    def requirement_view(id):
        req = db.session.get(Requirement, id) or abort(404)
        return render_template("requirement.html", requirement=req)

    @app.route("/requirement/<int:id>/edit", methods=["GET", "POST"])
    @login_required
    def requirement_edit(id):
        req = db.session.get(Requirement, id) or abort(404)
        if req.author_id != current_user.id and not current_user.is_admin:
            abort(403)

        if request.method == "POST":
            req.title = request.form["title"].strip()
            req.description = request.form["description"].strip()
            req.category_id = request.form.get("category_id", type=int)
            req.priority = request.form["priority"]
            req.status = request.form["status"]
            db.session.commit()
            flash("Requirement updated.", "success")
            return redirect(url_for("requirement_view", id=req.id))

        categories = Category.query.order_by(Category.name).all()
        return render_template(
            "requirement_form.html",
            requirement=req,
            categories=categories,
            statuses=Requirement.STATUSES,
            priorities=Requirement.PRIORITIES,
        )

    @app.route("/requirement/<int:id>/delete", methods=["POST"])
    @login_required
    def requirement_delete(id):
        req = db.session.get(Requirement, id) or abort(404)
        if req.author_id != current_user.id and not current_user.is_admin:
            abort(403)
        db.session.delete(req)
        db.session.commit()
        flash("Requirement deleted.", "info")
        return redirect(url_for("index"))


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    app = create_app()
    app.run(host="192.168.9.96", port=5003, debug=True)
