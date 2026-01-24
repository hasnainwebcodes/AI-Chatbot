from flask import Flask, render_template, request, Response, stream_with_context, jsonify
import google.generativeai as genai
from flask_sqlalchemy import SQLAlchemy
from datetime import datetime
from werkzeug.security import generate_password_hash, check_password_hash
import jwt
from datetime import timedelta
from functools import wraps
import json

app = Flask(__name__)

# App Configuration
app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///chat.db"
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["SECRET_KEY"] = "your-secret-key-change-this"  # Change this in production!

db = SQLAlchemy(app)

# Gemini API
genai.configure(api_key="")
model = genai.GenerativeModel("gemini-flash-latest")

# ================= MODELS =================

class User(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    is_active = db.Column(db.Boolean, default=True)
    
    def set_password(self, password):
        self.password_hash = generate_password_hash(password)
    
    def check_password(self, password):
        return check_password_hash(self.password_hash, password)
    
    def to_dict(self):
        return {
            'id': self.id,
            'username': self.username,
            'email': self.email,
            'created_at': self.created_at.isoformat()
        }

class Chat(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)  # Link to user
    title = db.Column(db.String(100))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    messages = db.relationship("Message", backref="chat", lazy=True, cascade="all, delete-orphan")

class Message(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    chat_id = db.Column(db.Integer, db.ForeignKey("chat.id"))
    role = db.Column(db.String(10))
    content = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

with app.app_context():
    db.create_all()

# ================= AUTH UTILITIES =================

def generate_token(user_id):
    """Generate JWT token"""
    payload = {
        'user_id': user_id,
        'exp': datetime.utcnow() + timedelta(hours=24),
        'iat': datetime.utcnow()
    }
    return jwt.encode(payload, app.config['SECRET_KEY'], algorithm='HS256')

def token_required(f):
    """Decorator to protect routes"""
    @wraps(f)
    def decorated(*args, **kwargs):
        token = request.headers.get('Authorization')
        
        if not token:
            return jsonify({'error': 'Token is missing'}), 401
        
        try:
            if token.startswith('Bearer '):
                token = token[7:]
            payload = jwt.decode(token, app.config['SECRET_KEY'], algorithms=['HS256'])
            current_user = User.query.get(payload['user_id'])
            if not current_user:
                return jsonify({'error': 'User not found'}), 401
        except jwt.ExpiredSignatureError:
            return jsonify({'error': 'Token has expired'}), 401
        except jwt.InvalidTokenError:
            return jsonify({'error': 'Invalid token'}), 401
        
        return f(current_user=current_user, *args, **kwargs)
    
    return decorated

# ================= AUTH ROUTES =================

@app.route("/login", methods=["GET", "POST"])
def login_function():
    if request.method == "POST":
        try:
            data = request.get_json()
            username = data.get('username', '').strip()
            password = data.get('password', '')
            
            if not username or not password:
                return jsonify({'error': 'Username and password required'}), 400
            
            # Find user by username or email
            user = User.query.filter(
                (User.username == username) | (User.email == username)
            ).first()
            
            if not user or not user.check_password(password):
                return jsonify({'error': 'Invalid credentials'}), 401
            
            # Generate token
            token = generate_token(user.id)
            
            return jsonify({
                'message': 'Login successful',
                'token': token,
                'user': user.to_dict()
            }), 200
            
        except Exception as e:
            return jsonify({'error': f'Login failed: {str(e)}'}), 500
    
    return render_template("login.html")

@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        try:
            data = request.get_json()
            username = data.get('username', '').strip()
            email = data.get('email', '').strip()
            password = data.get('password', '')
            
            # Validation
            if not username or not email or not password:
                return jsonify({'error': 'All fields are required'}), 400
            
            if len(username) < 3:
                return jsonify({'error': 'Username must be at least 3 characters'}), 400
            
            if len(password) < 8:
                return jsonify({'error': 'Password must be at least 8 characters'}), 400
            
            # Check if user already exists
            if User.query.filter_by(username=username).first():
                return jsonify({'error': 'Username already exists'}), 409
            
            if User.query.filter_by(email=email).first():
                return jsonify({'error': 'Email already registered'}), 409
            
            # Create new user
            new_user = User(username=username, email=email)
            new_user.set_password(password)
            
            db.session.add(new_user)
            db.session.commit()
            
            # Generate token
            token = generate_token(new_user.id)
            
            return jsonify({
                'message': 'Registration successful',
                'token': token,
                'user': new_user.to_dict()
            }), 201
            
        except Exception as e:
            db.session.rollback()
            return jsonify({'error': f'Registration failed: {str(e)}'}), 500
    
    return render_template("register.html")

# ================= EXISTING ROUTES =================

@app.route("/")
def index():
    return render_template("index.html")

@app.route("/chat_stream", methods=["POST"])
def chat_stream():
    data = request.get_json()
    user_message = data.get("message", "").strip()
    chat_id = data.get("chat_id")

    if not user_message:
        return Response(json.dumps({"reply": "Please type something."}),
                        mimetype="application/json")

    # Save user message
    if chat_id:
        user_msg = Message(chat_id=chat_id, role="user", content=user_message)
        db.session.add(user_msg)
        db.session.commit()

    def generate():
        try:
            bot_msg_obj = None
            for chunk in model.generate_content(user_message, stream=True):
                text = getattr(chunk, "text", "")
                if text:
                    if chat_id:
                        if not bot_msg_obj:
                            bot_msg_obj = Message(chat_id=chat_id, role="bot", content="")
                            db.session.add(bot_msg_obj)
                        bot_msg_obj.content += text
                        db.session.commit()
                    yield f"data: {text}\n\n"
            yield "data: [DONE]\n\n"
        except Exception as e:
            print(str(e))
            yield f"data: The system can't generate the answer\n\n"

    return Response(stream_with_context(generate()), mimetype="text/event-stream")

@app.route("/new_chat", methods=["POST"])
@token_required  # ← Protect this route (require login)
def new_chat(current_user):  # ← Get the logged-in user
    data = request.get_json()
    title = data.get("title", "Untitled Chat")
    
    # Link chat to the logged-in user
    chat = Chat(title=title, user_id=current_user.id)  # ← Save user_id
    
    db.session.add(chat)
    db.session.commit()
    
    return jsonify({"chat_id": chat.id, "title": chat.title})

@app.route("/chats")
@token_required  # ← Protect this route (require login)
def chats(current_user):  # ← Get the logged-in user
    # Get only this user's chats
    user_chats = Chat.query.filter_by(user_id=current_user.id).order_by(Chat.id.desc()).all()
    
    return jsonify([{"id": c.id, "title": c.title} for c in user_chats])

@app.route("/messages/<int:chat_id>")
def messages(chat_id):
    msgs = Message.query.filter_by(chat_id=chat_id).order_by(Message.id).all()
    return jsonify([
        {"role": m.role, "content": m.content}
        for m in msgs
    ])

@app.route("/delete_chat/<int:chat_id>", methods=["DELETE"])
def delete_chat(chat_id):
    chat = Chat.query.get_or_404(chat_id)
    Message.query.filter_by(chat_id=chat_id).delete()
    db.session.delete(chat)
    db.session.commit()
    return jsonify({"status": "deleted"})

if __name__ == "__main__":
    app.run(port=3010)