import csv
import io
import os
from datetime import datetime, timezone

import pymysql
from flask import (
    Flask,
    Response,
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


class Project(db.Model):
    __tablename__ = "projects"
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), unique=True, nullable=False)
    description = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))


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
    project_id = db.Column(db.Integer, db.ForeignKey("projects.id"))
    project_ref = db.relationship("Project", backref=db.backref("requirements", lazy="dynamic"))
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

        project = request.args.get("project", "", type=int)
        if project:
            query = query.filter_by(project_id=project)

        query = query.order_by(Requirement.updated_at.desc())
        pagination = query.paginate(page=page, per_page=ITEMS_PER_PAGE, error_out=False)

        categories = Category.query.order_by(Category.name).all()
        projects = Project.query.order_by(Project.name).all()
        return render_template(
            "requirements.html",
            requirements=pagination.items,
            pagination=pagination,
            categories=categories,
            projects=projects,
            statuses=Requirement.STATUSES,
            priorities=Requirement.PRIORITIES,
            filters={
                "q": search,
                "status": status,
                "category": category,
                "priority": priority,
                "project": project,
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
                project_id=request.form.get("project_id", type=int),
                priority=request.form["priority"],
                status=request.form["status"],
                author_id=current_user.id,
            )
            db.session.add(req)
            db.session.commit()
            flash("Requirement created.", "success")
            return redirect(url_for("requirement_view", id=req.id))

        categories = Category.query.order_by(Category.name).all()
        projects = Project.query.order_by(Project.name).all()
        return render_template(
            "requirement_form.html",
            requirement=None,
            categories=categories,
            projects=projects,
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
            req.project_id = request.form.get("project_id", type=int)
            req.priority = request.form["priority"]
            req.status = request.form["status"]
            db.session.commit()
            flash("Requirement updated.", "success")
            return redirect(url_for("requirement_view", id=req.id))

        categories = Category.query.order_by(Category.name).all()
        projects = Project.query.order_by(Project.name).all()
        return render_template(
            "requirement_form.html",
            requirement=req,
            categories=categories,
            projects=projects,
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

    # -- Export -------------------------------------------------------------

    @app.route("/export")
    @login_required
    def export_csv():
        query = Requirement.query

        # Apply same filters as index
        search = request.args.get("q", "").strip()
        if search:
            query = query.filter(
                db.or_(
                    Requirement.title.ilike(f"%{search}%"),
                    Requirement.description.ilike(f"%{search}%"),
                )
            )
        status = request.args.get("status", "")
        if status:
            query = query.filter_by(status=status)
        category = request.args.get("category", "", type=int)
        if category:
            query = query.filter_by(category_id=category)
        priority = request.args.get("priority", "")
        if priority:
            query = query.filter_by(priority=priority)
        project = request.args.get("project", "", type=int)
        if project:
            query = query.filter_by(project_id=project)

        requirements = query.order_by(Requirement.updated_at.desc()).all()

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(["ID", "Title", "Description", "Project", "Category", "Priority", "Status", "Author", "Created", "Updated"])
        for req in requirements:
            writer.writerow([
                req.id,
                req.title,
                req.description or "",
                req.project_ref.name if req.project_ref else "",
                req.category_ref.name if req.category_ref else "",
                req.priority,
                req.status,
                req.author.username,
                req.created_at.strftime("%Y-%m-%d %H:%M"),
                req.updated_at.strftime("%Y-%m-%d %H:%M"),
            ])

        return Response(
            output.getvalue(),
            mimetype="text/csv",
            headers={"Content-Disposition": "attachment; filename=requirements.csv"},
        )

    # -- Users (admin) -----------------------------------------------------

    @app.route("/users")
    @login_required
    def users():
        if not current_user.is_admin:
            abort(403)
        all_users = User.query.order_by(User.username).all()
        return render_template("users.html", users=all_users)

    @app.route("/user/new", methods=["GET", "POST"])
    @login_required
    def user_new():
        if not current_user.is_admin:
            abort(403)
        if request.method == "POST":
            username = request.form["username"].strip()
            email = request.form["email"].strip()
            password = request.form["password"]
            role = request.form["role"]
            if User.query.filter_by(username=username).first():
                flash("Username already taken.", "danger")
                return redirect(url_for("user_new"))
            if User.query.filter_by(email=email).first():
                flash("Email already registered.", "danger")
                return redirect(url_for("user_new"))
            user = User(username=username, email=email, role=role)
            user.set_password(password)
            db.session.add(user)
            db.session.commit()
            flash("User created.", "success")
            return redirect(url_for("users"))
        return render_template("user_form.html", edit_user=None, roles=["admin", "user"])

    @app.route("/user/<int:id>/edit", methods=["GET", "POST"])
    @login_required
    def user_edit(id):
        if not current_user.is_admin:
            abort(403)
        user = db.session.get(User, id) or abort(404)
        if request.method == "POST":
            user.username = request.form["username"].strip()
            user.email = request.form["email"].strip()
            user.role = request.form["role"]
            password = request.form.get("password", "").strip()
            if password:
                user.set_password(password)
            db.session.commit()
            flash("User updated.", "success")
            return redirect(url_for("users"))
        return render_template("user_form.html", edit_user=user, roles=["admin", "user"])

    @app.route("/user/<int:id>/delete", methods=["POST"])
    @login_required
    def user_delete(id):
        if not current_user.is_admin:
            abort(403)
        user = db.session.get(User, id) or abort(404)
        if user.id == current_user.id:
            flash("Cannot delete your own account.", "danger")
            return redirect(url_for("users"))
        if user.requirements.count() > 0:
            flash("Cannot delete a user that has requirements. Reassign them first.", "danger")
            return redirect(url_for("users"))
        db.session.delete(user)
        db.session.commit()
        flash("User deleted.", "info")
        return redirect(url_for("users"))

    @app.route("/password", methods=["GET", "POST"])
    @login_required
    def change_password():
        if request.method == "POST":
            current_pw = request.form["current_password"]
            new_pw = request.form["new_password"]
            if not current_user.check_password(current_pw):
                flash("Current password is incorrect.", "danger")
                return redirect(url_for("change_password"))
            current_user.set_password(new_pw)
            db.session.commit()
            flash("Password changed.", "success")
            return redirect(url_for("index"))
        return render_template("change_password.html")

    # -- Categories (admin) -------------------------------------------------

    @app.route("/categories")
    @login_required
    def categories():
        if not current_user.is_admin:
            abort(403)
        all_categories = Category.query.order_by(Category.name).all()
        return render_template("categories.html", categories=all_categories)

    @app.route("/category/new", methods=["GET", "POST"])
    @login_required
    def category_new():
        if not current_user.is_admin:
            abort(403)
        if request.method == "POST":
            name = request.form["name"].strip()
            if Category.query.filter_by(name=name).first():
                flash("Category already exists.", "danger")
                return redirect(url_for("category_new"))
            db.session.add(Category(name=name))
            db.session.commit()
            flash("Category created.", "success")
            return redirect(url_for("categories"))
        return render_template("category_form.html", category=None)

    @app.route("/category/<int:id>/edit", methods=["GET", "POST"])
    @login_required
    def category_edit(id):
        if not current_user.is_admin:
            abort(403)
        cat = db.session.get(Category, id) or abort(404)
        if request.method == "POST":
            new_name = request.form["name"].strip()
            existing = Category.query.filter_by(name=new_name).first()
            if existing and existing.id != cat.id:
                flash("Category already exists.", "danger")
                return redirect(url_for("category_edit", id=cat.id))
            cat.name = new_name
            db.session.commit()
            flash("Category updated.", "success")
            return redirect(url_for("categories"))
        return render_template("category_form.html", category=cat)

    @app.route("/category/<int:id>/delete", methods=["POST"])
    @login_required
    def category_delete(id):
        if not current_user.is_admin:
            abort(403)
        cat = db.session.get(Category, id) or abort(404)
        if cat.requirements.count() > 0:
            flash("Cannot delete a category that has requirements.", "danger")
            return redirect(url_for("categories"))
        db.session.delete(cat)
        db.session.commit()
        flash("Category deleted.", "info")
        return redirect(url_for("categories"))

    # -- Projects -----------------------------------------------------------

    @app.route("/projects")
    @login_required
    def projects():
        all_projects = Project.query.order_by(Project.name).all()
        return render_template("projects.html", projects=all_projects)

    @app.route("/project/new", methods=["GET", "POST"])
    @login_required
    def project_new():
        if request.method == "POST":
            name = request.form["name"].strip()
            if Project.query.filter_by(name=name).first():
                flash("Project name already exists.", "danger")
                return redirect(url_for("project_new"))
            proj = Project(
                name=name,
                description=request.form["description"].strip(),
            )
            db.session.add(proj)
            db.session.commit()
            flash("Project created.", "success")
            return redirect(url_for("project_view", id=proj.id))
        return render_template("project_form.html", project=None)

    @app.route("/project/<int:id>")
    @login_required
    def project_view(id):
        proj = db.session.get(Project, id) or abort(404)
        page = request.args.get("page", 1, type=int)
        pagination = proj.requirements.order_by(
            Requirement.updated_at.desc()
        ).paginate(page=page, per_page=ITEMS_PER_PAGE, error_out=False)
        return render_template(
            "project.html",
            project=proj,
            requirements=pagination.items,
            pagination=pagination,
        )

    @app.route("/project/<int:id>/edit", methods=["GET", "POST"])
    @login_required
    def project_edit(id):
        if not current_user.is_admin:
            abort(403)
        proj = db.session.get(Project, id) or abort(404)
        if request.method == "POST":
            new_name = request.form["name"].strip()
            existing = Project.query.filter_by(name=new_name).first()
            if existing and existing.id != proj.id:
                flash("Project name already exists.", "danger")
                return redirect(url_for("project_edit", id=proj.id))
            proj.name = new_name
            proj.description = request.form["description"].strip()
            db.session.commit()
            flash("Project updated.", "success")
            return redirect(url_for("project_view", id=proj.id))
        return render_template("project_form.html", project=proj)

    @app.route("/project/<int:id>/delete", methods=["POST"])
    @login_required
    def project_delete(id):
        if not current_user.is_admin:
            abort(403)
        proj = db.session.get(Project, id) or abort(404)
        if proj.requirements.count() > 0:
            flash("Cannot delete a project that has requirements.", "danger")
            return redirect(url_for("project_view", id=proj.id))
        db.session.delete(proj)
        db.session.commit()
        flash("Project deleted.", "info")
        return redirect(url_for("projects"))


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    app = create_app()
    app.run(host="192.168.9.96", port=5003, debug=True)
