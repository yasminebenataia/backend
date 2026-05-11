# -*- coding: utf-8 -*-
import sys
sys.stdout.reconfigure(encoding='utf-8')

from fastapi import FastAPI, HTTPException, File, UploadFile, Header,Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from typing import Optional
import pandas as pd
import joblib
import os
import shutil
import uuid
from sqlalchemy import create_engine, text
from datetime import datetime, timedelta
from jose import JWTError, jwt
import hashlib
import secrets
import json

# ─── App ─────────────────────────────────────────────────────────────
app = FastAPI(title="Car Price Prediction API")

# ─── CORS ─────────────────────────────────────────────────────────────
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://localhost",
        "http://localhost:80",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["*"],
)

@app.middleware("http")
async def force_utf8(request: Request, call_next):
    response = await call_next(request)
    if "application/json" in response.headers.get("content-type", ""):
        response.headers["content-type"] = "application/json; charset=utf-8"
    return response

# ─── Static files ─────────────────────────────────────────────────────
os.makedirs("static/images", exist_ok=True)
app.mount("/static", StaticFiles(directory="static"), name="static")

# ─── Modèle ML ───────────────────────────────────────────────────────
MODEL_PATH = "best_model.pkl"
if os.path.exists(MODEL_PATH):
    model = joblib.load(MODEL_PATH)
else:
    model = None

# ─── Base de données PostgreSQL ───────────────────────────────────────
DATABASE_URL = "postgresql://postgres:adminadmin@localhost:5433/automarket"
engine = create_engine(
    DATABASE_URL,
    connect_args={"client_encoding": "utf8"},
    pool_pre_ping=True,
    echo=False
)

# ─── Config JWT ───────────────────────────────────────────────────────
SECRET_KEY = "ton_secret_key_change_moi"
ALGORITHM  = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 24

# ─── Fonctions Auth ───────────────────────────────────────────────────
def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    hashed = hashlib.sha256((password + salt).encode()).hexdigest()
    return f"{salt}:{hashed}"

def verify_password(plain: str, hashed_with_salt: str) -> bool:
    try:
        salt, hashed = hashed_with_salt.split(":")
        return hashlib.sha256((plain + salt).encode()).hexdigest() == hashed
    except:
        return False

def create_token(data: dict) -> str:
    to_encode = data.copy()
    expire = datetime.utcnow() + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)

def get_user_id_from_token(authorization: str) -> int:
    try:
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="Token manquant")
        token = authorization.split(" ")[1]
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        return int(payload.get("sub"))
    except JWTError:
        raise HTTPException(status_code=401, detail="Token invalide")

# ✅ FONCTION ROBUSTE — parse les images peu importe le type PostgreSQL
def parse_images(raw):
    if not raw:
        return []
    # Déjà une liste Python (TEXT[])
    if isinstance(raw, list):
        return [str(img) for img in raw if img]
    # JSON string : '["url1","url2"]'
    if isinstance(raw, str) and raw.strip().startswith("["):
        try:
            parsed = json.loads(raw)
            return [str(i) for i in parsed if i]
        except:
            pass
    # String simple : une seule URL
    if isinstance(raw, str) and raw.startswith("http"):
        return [raw]
    return []

# ─── NOUVELLE FONCTION NOTIFICATION ───────────────────────────────────
def create_notifications_new_car(
    conn, car_id: int, seller_id: int,
    marque: str, modele: str, gouvernorat: str,
    energie: str, carrosserie: str,
    prix: float, kilometrage: float, age_voiture: int
):
    try:
        # Récupérer tous les users avec leurs préférences (sauf le vendeur)
        users_with_prefs = conn.execute(text("""
            SELECT
                u.id,
                p.marques, p.carrosseries, p.energies, p.gouvernorats,
                p.budget_min, p.budget_max, p.km_max, p.age_max,
                p.notify_enabled
            FROM users u
            LEFT JOIN user_preferences p ON p.user_id = u.id
            WHERE u.id != :seller_id
        """), {"seller_id": seller_id}).fetchall()

        for u in users_with_prefs:

            # ✅ Si l'utilisateur a des préférences et notify_enabled = False → skip
            if u.notify_enabled is False:
                continue

            # ✅ Vérifier les critères si l'utilisateur a des préférences
            has_prefs = any([
                u.marques, u.carrosseries, u.energies,
                u.gouvernorats, u.budget_max, u.km_max
            ])

            if has_prefs:
                match = True

                # Vérifier marque
                if u.marques and len(u.marques) > 0:
                    if marque not in u.marques:
                        match = False

                # Vérifier carrosserie
                if match and u.carrosseries and len(u.carrosseries) > 0:
                    if carrosserie not in u.carrosseries:
                        match = False

                # Vérifier energie
                if match and u.energies and len(u.energies) > 0:
                    if energie not in u.energies:
                        match = False

                # Vérifier gouvernorat
                if match and u.gouvernorats and len(u.gouvernorats) > 0:
                    if gouvernorat not in u.gouvernorats:
                        match = False

                # Vérifier budget
                if match and prix is not None:
                    budget_min = u.budget_min or 0
                    budget_max = u.budget_max or 999999
                    if not (budget_min <= prix <= budget_max):
                        match = False

                # Vérifier km
                if match and kilometrage is not None and u.km_max:
                    if kilometrage > u.km_max:
                        match = False

                # Vérifier age
                if match and age_voiture is not None and u.age_max:
                    if age_voiture > u.age_max:
                        match = False

                if not match:
                    continue  # ← ne pas notifier cet utilisateur

            # ✅ Créer la notification
            title = f"Nouvelle annonce : {marque} {modele or ''}"
            body  = f"{gouvernorat} · {prix:,.0f} TND" if prix else f"{gouvernorat}"

            conn.execute(text("""
                INSERT INTO notifications (user_id, type, title, body, car_id)
                VALUES (:uid, 'new_car', :title, :body, :car_id)
            """), {
                "uid":    u.id,
                "title":  title,
                "body":   body,
                "car_id": car_id,
            })

    except Exception as e:
        print(f"Erreur notifications: {e}")

# ─── Schémas Pydantic ─────────────────────────────────────────────────
class CarData(BaseModel):
    Marque: str
    Kilometrage: float
    Energie: str
    Boite_vitesse: str
    Puissance_fiscale: int
    Puissance_ch: Optional[int] = None
    Transmission: str
    Carrosserie: str
    Proprietaires: int
    Gouvernorat: str
    Couleur_exterieure: Optional[str] = None
    Couleur_interieure: Optional[str] = None
    Sellerie: Optional[str] = None
    Nombre_places: Optional[int] = None
    Nombre_portes: Optional[int] = None
    Cylindree: Optional[float] = None
    age_voiture: Optional[int] = None

class CarAnnonce(BaseModel):
    marque: str
    modele: Optional[str] = None
    kilometrage: float
    energie: str
    boite_vitesse: str
    puissance_fiscale: int
    puissance_ch: Optional[int] = None
    carrosserie: str
    gouvernorat: str
    couleur_exterieure: Optional[str] = None
    couleur_interieure: Optional[str] = None
    sellerie: Optional[str] = None
    nombre_places: Optional[int] = None
    nombre_portes: Optional[int] = None
    cylindree: Optional[float] = None
    age_voiture: Optional[int] = None
    prix: Optional[float] = None
    description: Optional[str] = None
    image_url: Optional[str] = None
    vendeur_nom: Optional[str] = None
    vendeur_telephone: Optional[str] = None
    images: Optional[list] = None

class UserRegister(BaseModel):
    nom: str
    prenom: str
    email: str
    password: str
    telephone: Optional[str] = None

class UserLogin(BaseModel):
    email: str
    password: str

class UserUpdate(BaseModel):
    nom:              Optional[str] = None
    prenom:           Optional[str] = None
    telephone:        Optional[str] = None
    gouvernorat:      Optional[str] = None
    bio:              Optional[str] = None
    email:            Optional[str] = None
    current_password: Optional[str] = None
    new_password:     Optional[str] = None

class ChangePassword(BaseModel):
    current_password: str
    new_password:     str

class MessageCreate(BaseModel):
    receiver_id: int
    car_id: int
    content: str

class CarStatut(BaseModel):
    statut: str

class NotifPreferences(BaseModel):
    budget_min:            Optional[float] = 0
    budget_max:            Optional[float] = 9999999
    marques:               Optional[list]  = []
    energies:              Optional[list]  = []
    carrosseries:          Optional[list]  = []
    gouvernorats:          Optional[list]  = []
    kilometrage_max:       Optional[float] = 999999
    annee_min:             Optional[int]   = 0
    notifications_actives: Optional[bool]  = True

# ─── CHAT ─────────────────────────────────────────────────────────────
@app.post("/messages")
def send_message(msg: MessageCreate, authorization: str = Header(None)):
    sender_id = get_user_id_from_token(authorization)
    try:
        with engine.connect() as conn:
            conv = conn.execute(text("""
                SELECT id FROM conversations
                WHERE (user1_id = :u1 AND user2_id = :u2 AND car_id = :car)
                   OR (user1_id = :u2 AND user2_id = :u1 AND car_id = :car)
            """), {"u1": sender_id, "u2": msg.receiver_id, "car": msg.car_id}).fetchone()
            if not conv:
                conv = conn.execute(text("""
                    INSERT INTO conversations (user1_id, user2_id, car_id)
                    VALUES (:u1, :u2, :car) RETURNING id
                """), {"u1": sender_id, "u2": msg.receiver_id, "car": msg.car_id})
                conv_id = conv.fetchone()[0]
            else:
                conv_id = conv[0]
            conn.execute(text("""
                INSERT INTO messages (sender_id, receiver_id, car_id, content)
                VALUES (:sender, :receiver, :car, :content)
            """), {"sender": sender_id, "receiver": msg.receiver_id, "car": msg.car_id, "content": msg.content})
            conn.commit()
            return {"success": True, "conversation_id": conv_id}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/conversations")
def get_conversations(authorization: str = Header(None)):
    user_id = get_user_id_from_token(authorization)
    try:
        with engine.connect() as conn:
            rows = conn.execute(text("""
                SELECT c.id, c.car_id, ca.marque, ca.modele, ca.image_url,
                    CASE WHEN c.user1_id = :uid THEN c.user2_id ELSE c.user1_id END as other_id,
                    CASE WHEN c.user1_id = :uid THEN u2.prenom ELSE u1.prenom END as other_prenom,
                    CASE WHEN c.user1_id = :uid THEN u2.nom    ELSE u1.nom    END as other_nom,
                    (SELECT content FROM messages m WHERE m.car_id = c.car_id
                     AND ((m.sender_id = :uid AND m.receiver_id != :uid) OR (m.receiver_id = :uid AND m.sender_id != :uid))
                     ORDER BY m.created_at DESC LIMIT 1) as last_message,
                    (SELECT created_at FROM messages m WHERE m.car_id = c.car_id
                     AND ((m.sender_id = :uid AND m.receiver_id != :uid) OR (m.receiver_id = :uid AND m.sender_id != :uid))
                     ORDER BY m.created_at DESC LIMIT 1) as last_at,
                    (SELECT COUNT(*) FROM messages m WHERE m.receiver_id = :uid AND m.car_id = c.car_id AND m.is_read = FALSE) as unread_count
                FROM conversations c
                JOIN users u1 ON c.user1_id = u1.id
                JOIN users u2 ON c.user2_id = u2.id
                JOIN cars  ca ON c.car_id   = ca.id
                WHERE c.user1_id = :uid OR c.user2_id = :uid
                ORDER BY last_at DESC NULLS LAST
            """), {"uid": user_id}).fetchall()
            return [{
                "id": row.id, "car_id": row.car_id, "marque": row.marque,
                "modele": row.modele or "",
                "image_url": row.image_url or "https://images.unsplash.com/photo-1492144534655-ae79c964c9d7?w=800",
                "other_id": row.other_id, "other_prenom": row.other_prenom, "other_nom": row.other_nom,
                "last_message": row.last_message or "", "last_at": str(row.last_at) if row.last_at else "",
                "unread_count": row.unread_count,
            } for row in rows]
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/messages/{other_id}/{car_id}")
def get_messages(other_id: int, car_id: int, authorization: str = Header(None)):
    user_id = get_user_id_from_token(authorization)
    try:
        with engine.connect() as conn:
            conn.execute(text("""
                UPDATE messages SET is_read = TRUE
                WHERE receiver_id = :uid AND sender_id = :other AND car_id = :car
            """), {"uid": user_id, "other": other_id, "car": car_id})
            conn.commit()
            rows = conn.execute(text("""
                SELECT m.id, m.sender_id, m.receiver_id, m.content, m.is_read, m.created_at, u.prenom as sender_prenom
                FROM messages m JOIN users u ON m.sender_id = u.id
                WHERE m.car_id = :car
                AND ((m.sender_id = :uid AND m.receiver_id = :other) OR (m.sender_id = :other AND m.receiver_id = :uid))
                ORDER BY m.created_at ASC
            """), {"uid": user_id, "other": other_id, "car": car_id}).fetchall()
            return [{"id": row.id, "sender_id": row.sender_id, "receiver_id": row.receiver_id,
                     "content": row.content, "is_read": row.is_read, "created_at": str(row.created_at),
                     "sender_prenom": row.sender_prenom, "is_mine": row.sender_id == user_id} for row in rows]
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/unread-count")
def get_unread_count(authorization: str = Header(None)):
    user_id = get_user_id_from_token(authorization)
    try:
        with engine.connect() as conn:
            row = conn.execute(text("SELECT COUNT(*) as count FROM messages WHERE receiver_id = :uid AND is_read = FALSE"), {"uid": user_id}).fetchone()
            return {"unread": row.count}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# ─── ENDPOINTS ────────────────────────────────────────────────────────
@app.get("/")
def root():
    return {"message": "Car Price Prediction API", "model_loaded": model is not None, "version": "1.0.0"}

@app.get("/health")
def health_check():
    if model:
        return {"status": "ok", "model_loaded": True}
    return {"status": "degraded", "model_loaded": False}

@app.post("/predict")
def predict_price(data: CarData):
    if not model:
        raise HTTPException(status_code=503, detail="Model not available")
    try:
        input_df = pd.DataFrame([data.model_dump()])
        prediction = model.predict(input_df)[0]
        return {"predicted_price": float(prediction), "currency": "TND", "marque": data.Marque,
                "details": {"kilometrage": data.Kilometrage, "annee": 2026 - data.age_voiture if data.age_voiture else None, "energie": data.Energie}}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/predict_batch")
def predict_batch(request: dict):
    if not model:
        raise HTTPException(status_code=503, detail="Model not available")
    try:
        import io
        df = pd.read_csv(io.StringIO(request["csv_data"]))
        predictions = model.predict(df)
        df["Predicted_Price"] = predictions
        return df.to_dict(orient="records")
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

# ─── VOITURES ─────────────────────────────────────────────────────────
@app.post("/cars")
def create_car(car: CarAnnonce, authorization: str = Header(None)):
    user_id = get_user_id_from_token(authorization)
    try:
        with engine.connect() as conn:
            user_row = conn.execute(text("SELECT nom, prenom, telephone FROM users WHERE id = :id"), {"id": user_id}).fetchone()
            vendeur_nom       = f"{user_row.prenom} {user_row.nom}" if user_row else None
            vendeur_telephone = user_row.telephone if user_row else None
            result = conn.execute(text("""
                INSERT INTO cars (
                    marque, modele, kilometrage, energie, boite_vitesse,
                    puissance_fiscale, puissance_ch, carrosserie, gouvernorat,
                    couleur_exterieure, couleur_interieure, sellerie,
                    nombre_places, nombre_portes, cylindree, age_voiture,
                    prix, description, image_url, user_id,
                    vendeur_nom, vendeur_telephone, images
                ) VALUES (
                    :marque, :modele, :kilometrage, :energie, :boite_vitesse,
                    :puissance_fiscale, :puissance_ch, :carrosserie, :gouvernorat,
                    :couleur_exterieure, :couleur_interieure, :sellerie,
                    :nombre_places, :nombre_portes, :cylindree, :age_voiture,
                    :prix, :description, :image_url, :user_id,
                    :vendeur_nom, :vendeur_telephone, :images
                ) RETURNING id
            """), {**car.model_dump(), "user_id": user_id, "vendeur_nom": vendeur_nom,
                   "vendeur_telephone": vendeur_telephone, "images": car.images})
            conn.commit()
            new_id = result.fetchone()[0]
            
            # ✅ NOUVEL APPEL DE LA FONCTION DE NOTIFICATION
            create_notifications_new_car(
                conn,
                car_id=new_id,
                seller_id=user_id,
                marque=car.marque,
                modele=car.modele or "",
                gouvernorat=car.gouvernorat,
                energie=car.energie,
                carrosserie=car.carrosserie,
                prix=car.prix or 0,
                kilometrage=car.kilometrage,
                age_voiture=car.age_voiture or 0,
            )
            conn.commit()
            return {"success": True, "id": new_id, "message": "Annonce publiée !"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.put("/cars/{car_id}/statut")
def update_car_statut(car_id: int, data: CarStatut, authorization: str = Header(None)):
    user_id = get_user_id_from_token(authorization)
    try:
        with engine.connect() as conn:
            row = conn.execute(text("SELECT user_id FROM cars WHERE id = :id"), {"id": car_id}).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Annonce introuvable")
            if row.user_id != user_id:
                raise HTTPException(status_code=403, detail="Non autorisé")
            if data.statut not in ["disponible", "vendue"]:
                raise HTTPException(status_code=400, detail="Statut invalide")
            conn.execute(text("UPDATE cars SET statut = :statut WHERE id = :id"), {"statut": data.statut, "id": car_id})
            conn.commit()
            return {"success": True, "statut": data.statut}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/cars")
def get_cars(limit: int = 1000):
    try:
        with engine.connect() as conn:
            result = conn.execute(text("SELECT * FROM cars ORDER BY created_at DESC LIMIT :limit"), {"limit": limit})
            rows = result.fetchall()
            cars = []
            for row in rows:
                cars.append({
                    "id":                row.id,
                    "make":              row.marque,
                    "model":             row.modele or "",
                    "mileage":           row.kilometrage,
                    "fuel":              row.energie,
                    "transmission":      row.boite_vitesse,
                    "puissance_fiscale": row.puissance_fiscale,
                    "carrosserie":       row.carrosserie,
                    "statut":            row.statut or "disponible",
                    "location":          row.gouvernorat,
                    "price":             row.prix or 0,
                    "year":              2026 - (row.age_voiture or 0),
                    "image":             row.image_url or "https://images.unsplash.com/photo-1492144534655-ae79c964c9d7?w=800",
                    "images":            parse_images(row.images),
                    "badge":             "Nouveau",
                    "description":       row.description or "",
                })
            return cars
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/cars/{car_id}")
def get_car(car_id: int):
    try:
        with engine.connect() as conn:
            result = conn.execute(text("""
                SELECT c.*, u.email as vendeur_email
                FROM cars c LEFT JOIN users u ON c.user_id = u.id
                WHERE c.id = :id
            """), {"id": car_id})
            row = result.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Annonce introuvable")

            images_parsed = parse_images(row.images)

            return {
                "id":                 row.id,
                "make":               row.marque,
                "model":              row.modele or "",
                "mileage":            row.kilometrage,
                "fuel":               row.energie,
                "transmission":       row.boite_vitesse,
                "puissance_fiscale":  row.puissance_fiscale,
                "carrosserie":        row.carrosserie,
                "location":           row.gouvernorat,
                "statut":             row.statut or "disponible",
                "price":              row.prix or 0,
                "year":               2026 - (row.age_voiture or 0),
                "image":              images_parsed[0] if images_parsed else (row.image_url or "https://images.unsplash.com/photo-1492144534655-ae79c964c9d7?w=800"),
                "badge":              "Nouveau",
                "description":        row.description or "",
                "couleur_exterieure": row.couleur_exterieure,
                "couleur_interieure": row.couleur_interieure,
                "sellerie":           row.sellerie,
                "nombre_places":      row.nombre_places,
                "nombre_portes":      row.nombre_portes,
                "cylindree":          row.cylindree,
                "vendeur_nom":        row.vendeur_nom or "Vendeur",
                "vendeur_telephone":  row.vendeur_telephone or None,
                "vendeur_email":      row.vendeur_email or None,
                "user_id":            row.user_id,
                "created_at":         str(row.created_at),
                "images":             images_parsed,
            }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/my-cars")
def get_my_cars(authorization: str = Header(None)):
    user_id = get_user_id_from_token(authorization)
    try:
        with engine.connect() as conn:
            result = conn.execute(text("SELECT * FROM cars WHERE user_id = :user_id ORDER BY created_at DESC"), {"user_id": user_id})
            rows = result.fetchall()
            cars = []
            for row in rows:
                cars.append({
                    "id": row.id, "make": row.marque, "model": row.modele or "",
                    "mileage": row.kilometrage, "fuel": row.energie, "transmission": row.boite_vitesse,
                    "carrosserie": row.carrosserie, "location": row.gouvernorat,
                    "statut": row.statut or "disponible", "price": row.prix or 0,
                    "year": 2026 - (row.age_voiture or 0),
                    "image": row.image_url or "https://images.unsplash.com/photo-1492144534655-ae79c964c9d7?w=800",
                    "badge": "Mon annonce", "description": row.description or "", "created_at": str(row.created_at),
                })
            return cars
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.delete("/cars/{car_id}")
def delete_car(car_id: int, authorization: str = Header(None)):
    user_id = get_user_id_from_token(authorization)
    try:
        with engine.connect() as conn:
            row = conn.execute(text("SELECT user_id FROM cars WHERE id = :id"), {"id": car_id}).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Annonce introuvable")
            if row.user_id != user_id:
                raise HTTPException(status_code=403, detail="Non autorisé")
            conn.execute(text("DELETE FROM cars WHERE id = :id"), {"id": car_id})
            conn.commit()
            return {"success": True, "message": "Annonce supprimée"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# ─── Upload image ─────────────────────────────────────────────────────
@app.post("/upload-image")
async def upload_image(file: UploadFile = File(...)):
    try:
        allowed = ["jpg", "jpeg", "png", "webp"]
        ext = file.filename.split(".")[-1].lower()
        if ext not in allowed:
            raise HTTPException(status_code=400, detail="Format non supporté.")
        filename = f"{uuid.uuid4()}.{ext}"
        path = f"static/images/{filename}"
        with open(path, "wb") as buffer:
            shutil.copyfileobj(file.file, buffer)
        return {"image_url": f"http://localhost:8000/static/images/{filename}", "filename": filename}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# ─── Auth ─────────────────────────────────────────────────────────────
@app.post("/auth/register")
async def register(request: Request):
    try:
        body_bytes = await request.body()
        try:
            body_str = body_bytes.decode('utf-8')
        except UnicodeDecodeError:
            body_str = body_bytes.decode('utf-8', errors='ignore')
        data = json.loads(body_str)
        nom = data.get("nom", "").strip()
        prenom = data.get("prenom", "").strip()
        email = data.get("email", "").strip()
        password = data.get("password", "").strip()
        telephone = data.get("telephone", "")
        if not all([nom, prenom, email, password]):
            raise HTTPException(status_code=400, detail="Tous les champs sont requis")
        with engine.connect() as conn:
            existing = conn.execute(text("SELECT id FROM users WHERE email = :email"), {"email": email}).fetchone()
            if existing:
                raise HTTPException(status_code=400, detail="Cet email est déjà utilisé")
            result = conn.execute(text("""
                INSERT INTO users (nom, prenom, email, password_hash, telephone)
                VALUES (:nom, :prenom, :email, :password_hash, :telephone)
                RETURNING id, nom, prenom, email, avatar_url
            """), {"nom": nom, "prenom": prenom, "email": email, "password_hash": hash_password(password), "telephone": telephone})
            conn.commit()
            row = result.fetchone()
            token = create_token({"sub": str(row.id), "email": row.email})
            return {"access_token": token, "token_type": "bearer",
                    "user": {"id": row.id, "nom": row.nom, "prenom": row.prenom, "email": row.email, "avatar_url": row.avatar_url or ""}}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Erreur serveur: {str(e)}")

@app.post("/auth/login")
async def login(request: Request):
    try:
        body_bytes = await request.body()
        try:
            body_str = body_bytes.decode('utf-8')
        except UnicodeDecodeError:
            body_str = body_bytes.decode('utf-8', errors='ignore')
        data = json.loads(body_str)
        email = data.get("email", "").strip()
        password = data.get("password", "").strip()
        if not email or not password:
            raise HTTPException(status_code=400, detail="Email et mot de passe requis")
        with engine.connect() as conn:
            row = conn.execute(text("SELECT * FROM users WHERE email = :email"), {"email": email}).fetchone()
            if not row or not verify_password(password, row.password_hash):
                raise HTTPException(status_code=401, detail="Email ou mot de passe incorrect")
            token = create_token({"sub": str(row.id), "email": row.email})
            return {"access_token": token, "token_type": "bearer",
                    "user": {"id": row.id, "nom": row.nom, "prenom": row.prenom, "email": row.email, "avatar_url": row.avatar_url or ""}}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Erreur serveur: {str(e)}")

@app.get("/auth/me")
def get_me(authorization: str = None):
    try:
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="Token manquant")
        token = authorization.split(" ")[1]
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        user_id = payload.get("sub")
        with engine.connect() as conn:
            row = conn.execute(text("SELECT id, nom, prenom, email FROM users WHERE id = :id"), {"id": int(user_id)}).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Utilisateur introuvable")
            return {"id": row.id, "nom": row.nom, "prenom": row.prenom, "email": row.email}
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=401, detail="Token invalide")

@app.get("/auth/profile")
def get_profile(authorization: str = Header(None)):
    user_id = get_user_id_from_token(authorization)
    try:
        with engine.connect() as conn:
            row = conn.execute(text("SELECT * FROM users WHERE id = :id"), {"id": user_id}).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Utilisateur introuvable")
            return {"id": row.id, "nom": row.nom, "prenom": row.prenom, "email": row.email,
                    "telephone": row.telephone or "", "avatar_url": row.avatar_url or "",
                    "gouvernorat": row.gouvernorat or "", "bio": row.bio or "", "created_at": str(row.created_at)}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.put("/auth/profile")
def update_profile(data: UserUpdate, authorization: str = Header(None)):
    user_id = get_user_id_from_token(authorization)
    try:
        with engine.connect() as conn:
            user = conn.execute(text("SELECT * FROM users WHERE id = :id"), {"id": user_id}).fetchone()
            if not user:
                raise HTTPException(status_code=404, detail="Utilisateur introuvable")
            email_changed    = data.email is not None and data.email != user.email
            password_changed = data.new_password is not None and data.new_password != ""
            if (email_changed or password_changed) and not data.current_password:
                raise HTTPException(status_code=400, detail="Mot de passe actuel requis")
            if (email_changed or password_changed) and not verify_password(data.current_password, user.password_hash):
                raise HTTPException(status_code=400, detail="Mot de passe actuel incorrect")
            if email_changed:
                existing = conn.execute(text("SELECT id FROM users WHERE email = :email AND id != :id"), {"email": data.email, "id": user_id}).fetchone()
                if existing:
                    raise HTTPException(status_code=400, detail="Cet email est déjà utilisé")
                conn.execute(text("UPDATE users SET email = :email WHERE id = :id"), {"email": data.email, "id": user_id})
            if password_changed:
                conn.execute(text("UPDATE users SET password_hash = :hash WHERE id = :id"), {"hash": hash_password(data.new_password), "id": user_id})
            conn.execute(text("""
                UPDATE users SET nom=COALESCE(:nom,nom), prenom=COALESCE(:prenom,prenom),
                    telephone=COALESCE(:telephone,telephone), gouvernorat=COALESCE(:gouvernorat,gouvernorat),
                    bio=COALESCE(:bio,bio), updated_at=NOW()
                WHERE id=:id
            """), {"nom": data.nom, "prenom": data.prenom, "telephone": data.telephone,
                   "gouvernorat": data.gouvernorat, "bio": data.bio, "id": user_id})
            conn.commit()
            row = conn.execute(text("SELECT * FROM users WHERE id = :id"), {"id": user_id}).fetchone()
            new_token = create_token({"sub": str(row.id), "email": row.email}) if email_changed else None
            return {"success": True, "id": row.id, "nom": row.nom, "prenom": row.prenom, "email": row.email,
                    "telephone": row.telephone or "", "avatar_url": row.avatar_url or "",
                    "gouvernorat": row.gouvernorat or "", "bio": row.bio or "", "access_token": new_token}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/auth/avatar")
async def update_avatar(file: UploadFile = File(...), authorization: str = Header(None)):
    user_id = get_user_id_from_token(authorization)
    try:
        allowed = ["jpg","jpeg","png","webp"]
        ext = file.filename.split(".")[-1].lower()
        if ext not in allowed:
            raise HTTPException(status_code=400, detail="Format non supporté.")
        filename = f"avatar_{user_id}_{uuid.uuid4()}.{ext}"
        path = f"static/images/{filename}"
        with open(path, "wb") as buffer:
            shutil.copyfileobj(file.file, buffer)
        avatar_url = f"http://localhost:8000/static/images/{filename}"
        with engine.connect() as conn:
            conn.execute(text("UPDATE users SET avatar_url = :url WHERE id = :id"), {"url": avatar_url, "id": user_id})
            conn.commit()
        return {"success": True, "avatar_url": avatar_url}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.put("/auth/password")
def change_password(data: ChangePassword, authorization: str = Header(None)):
    user_id = get_user_id_from_token(authorization)
    try:
        with engine.connect() as conn:
            row = conn.execute(text("SELECT password_hash FROM users WHERE id = :id"), {"id": user_id}).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Utilisateur introuvable")
            if not verify_password(data.current_password, row.password_hash):
                raise HTTPException(status_code=400, detail="Mot de passe actuel incorrect")
            conn.execute(text("UPDATE users SET password_hash = :hash WHERE id = :id"), {"hash": hash_password(data.new_password), "id": user_id})
            conn.commit()
            return {"success": True, "message": "Mot de passe mis à jour"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# ─── Vues ─────────────────────────────────────────────────────────────
@app.post("/cars/{car_id}/view")
def record_view(car_id: int, request: Request):
    try:
        viewer_ip = request.client.host
        with engine.connect() as conn:
            existing = conn.execute(text("""
                SELECT id FROM car_views WHERE car_id = :car_id AND viewer_ip = :ip
                AND viewed_at > NOW() - INTERVAL '1 hour'
            """), {"car_id": car_id, "ip": viewer_ip}).fetchone()
            if not existing:
                conn.execute(text("INSERT INTO car_views (car_id, viewer_ip) VALUES (:car_id, :ip)"), {"car_id": car_id, "ip": viewer_ip})
                conn.commit()
        return {"success": True}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# ─── Dashboard ────────────────────────────────────────────────────────
@app.get("/dashboard/stats")
def get_dashboard_stats(authorization: str = Header(None)):
    user_id = get_user_id_from_token(authorization)
    try:
        with engine.connect() as conn:
            total_annonces   = conn.execute(text("SELECT COUNT(*) as count FROM cars WHERE user_id = :uid"), {"uid": user_id}).fetchone().count
            messages_non_lus = conn.execute(text("SELECT COUNT(*) as count FROM messages WHERE receiver_id = :uid AND is_read = FALSE"), {"uid": user_id}).fetchone().count
            total_messages   = conn.execute(text("SELECT COUNT(*) as count FROM messages WHERE receiver_id = :uid"), {"uid": user_id}).fetchone().count
            total_vues       = conn.execute(text("SELECT COUNT(*) as count FROM car_views cv JOIN cars c ON cv.car_id = c.id WHERE c.user_id = :uid"), {"uid": user_id}).fetchone().count
            vues_7j = conn.execute(text("""
                SELECT DATE(cv.viewed_at) as jour, COUNT(*) as vues FROM car_views cv
                JOIN cars c ON cv.car_id = c.id WHERE c.user_id = :uid AND cv.viewed_at > NOW() - INTERVAL '7 days'
                GROUP BY DATE(cv.viewed_at) ORDER BY jour ASC
            """), {"uid": user_id}).fetchall()
            annonces_vues = conn.execute(text("""
                SELECT c.id, c.marque, c.modele, c.prix, c.image_url, c.created_at, COUNT(cv.id) as vues
                FROM cars c LEFT JOIN car_views cv ON cv.car_id = c.id
                WHERE c.user_id = :uid GROUP BY c.id ORDER BY vues DESC LIMIT 5
            """), {"uid": user_id}).fetchall()
            annonces_par_mois = conn.execute(text("""
                SELECT TO_CHAR(created_at, 'Mon') as mois, COUNT(*) as count FROM cars
                WHERE user_id = :uid AND created_at > NOW() - INTERVAL '6 months'
                GROUP BY TO_CHAR(created_at, 'Mon'), DATE_TRUNC('month', created_at)
                ORDER BY DATE_TRUNC('month', created_at) ASC
            """), {"uid": user_id}).fetchall()
            return {
                "total_annonces": total_annonces, "total_messages": total_messages,
                "messages_non_lus": messages_non_lus, "total_vues": total_vues,
                "vues_7j": [{"jour": str(r.jour), "vues": r.vues} for r in vues_7j],
                "annonces_top": [{"id": r.id, "marque": r.marque, "modele": r.modele or "",
                                   "prix": r.prix or 0, "image_url": r.image_url or "https://images.unsplash.com/photo-1492144534655-ae79c964c9d7?w=400",
                                   "created_at": str(r.created_at), "vues": r.vues} for r in annonces_vues],
                "annonces_par_mois": [{"mois": r.mois, "count": r.count} for r in annonces_par_mois],
            }
    except Exception as e:
        print(f"❌ DASHBOARD ERROR: {str(e)}")
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))

# ─── Favoris ──────────────────────────────────────────────────────────
@app.get("/favorites")
def get_favorites(authorization: str = Header(None)):
    user_id = get_user_id_from_token(authorization)
    try:
        with engine.connect() as conn:
            rows = conn.execute(text("""
                SELECT c.* FROM favorites f JOIN cars c ON f.car_id = c.id
                WHERE f.user_id = :uid ORDER BY f.created_at DESC
            """), {"uid": user_id}).fetchall()
            return [{
                "id": row.id, "make": row.marque, "model": row.modele or "",
                "mileage": row.kilometrage, "fuel": row.energie, "transmission": row.boite_vitesse,
                "carrosserie": row.carrosserie, "statut": row.statut or "disponible",
                "location": row.gouvernorat, "price": row.prix or 0,
                "year": 2026 - (row.age_voiture or 0),
                "image": row.image_url or "https://images.unsplash.com/photo-1492144534655-ae79c964c9d7?w=800",
                "images": parse_images(row.images),
                "description": row.description or "", "created_at": str(row.created_at),
            } for row in rows]
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/favorites/{car_id}")
def add_favorite(car_id: int, authorization: str = Header(None)):
    user_id = get_user_id_from_token(authorization)
    try:
        with engine.connect() as conn:
            existing = conn.execute(text("SELECT id FROM favorites WHERE user_id = :uid AND car_id = :car_id"), {"uid": user_id, "car_id": car_id}).fetchone()
            if existing:
                return {"success": True, "message": "Déjà en favori"}
            conn.execute(text("INSERT INTO favorites (user_id, car_id) VALUES (:uid, :car_id)"), {"uid": user_id, "car_id": car_id})
            conn.commit()
            return {"success": True, "message": "Ajouté aux favoris"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.delete("/favorites/{car_id}")
def remove_favorite(car_id: int, authorization: str = Header(None)):
    user_id = get_user_id_from_token(authorization)
    try:
        with engine.connect() as conn:
            conn.execute(text("DELETE FROM favorites WHERE user_id = :uid AND car_id = :car_id"), {"uid": user_id, "car_id": car_id})
            conn.commit()
            return {"success": True, "message": "Retiré des favoris"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/favorites/ids")
def get_favorite_ids(authorization: str = Header(None)):
    user_id = get_user_id_from_token(authorization)
    try:
        with engine.connect() as conn:
            rows = conn.execute(text("SELECT car_id FROM favorites WHERE user_id = :uid"), {"uid": user_id}).fetchall()
            return {"ids": [r.car_id for r in rows]}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# ─── Notifications ────────────────────────────────────────────────────
@app.get("/notifications")
def get_notifications(authorization: str = Header(None)):
    user_id = get_user_id_from_token(authorization)
    try:
        with engine.connect() as conn:
            rows = conn.execute(text("""
                SELECT n.id, n.type, n.title, n.body, n.is_read, n.created_at, n.car_id,
                       c.marque, c.modele, c.image_url, c.gouvernorat
                FROM notifications n LEFT JOIN cars c ON n.car_id = c.id
                WHERE n.user_id = :uid ORDER BY n.created_at DESC LIMIT 30
            """), {"uid": user_id}).fetchall()
            return [{"id": row.id, "type": row.type, "title": row.title, "body": row.body,
                     "is_read": row.is_read, "created_at": str(row.created_at), "car_id": row.car_id,
                     "image_url": row.image_url or "https://images.unsplash.com/photo-1492144534655-ae79c964c9d7?w=200",
                     "marque": row.marque or "", "modele": row.modele or "", "gouvernorat": row.gouvernorat or ""} for row in rows]
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/notifications/unread-count")
def get_notif_unread_count(authorization: str = Header(None)):
    user_id = get_user_id_from_token(authorization)
    try:
        with engine.connect() as conn:
            row = conn.execute(text("SELECT COUNT(*) as count FROM notifications WHERE user_id = :uid AND is_read = FALSE"), {"uid": user_id}).fetchone()
            return {"unread": row.count}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.put("/notifications/{notif_id}/read")
def mark_notification_read(notif_id: int, authorization: str = Header(None)):
    user_id = get_user_id_from_token(authorization)
    try:
        with engine.connect() as conn:
            conn.execute(text("UPDATE notifications SET is_read = TRUE WHERE id = :id AND user_id = :uid"), {"id": notif_id, "uid": user_id})
            conn.commit()
            return {"success": True}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.put("/notifications/read-all")
def mark_all_read(authorization: str = Header(None)):
    user_id = get_user_id_from_token(authorization)
    try:
        with engine.connect() as conn:
            conn.execute(text("UPDATE notifications SET is_read = TRUE WHERE user_id = :uid AND is_read = FALSE"), {"uid": user_id})
            conn.commit()
            return {"success": True}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.delete("/notifications")
def delete_all_notifications(authorization: str = Header(None)):
    user_id = get_user_id_from_token(authorization)
    try:
        with engine.connect() as conn:
            conn.execute(text("DELETE FROM notifications WHERE user_id = :uid"), {"uid": user_id})
            conn.commit()
            return {"success": True}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# ─── Préférences notification ─────────────────────────────────────────
@app.get("/notification-preferences")
def get_notif_preferences(authorization: str = Header(None)):
    user_id = get_user_id_from_token(authorization)
    try:
        with engine.connect() as conn:
            row = conn.execute(text("SELECT * FROM notification_preferences WHERE user_id = :uid"), {"uid": user_id}).fetchone()
            if not row:
                return {"budget_min": 0, "budget_max": 9999999, "marques": [], "energies": [],
                        "carrosseries": [], "gouvernorats": [], "kilometrage_max": 999999,
                        "annee_min": 0, "notifications_actives": True}
            return {"budget_min": row.budget_min or 0, "budget_max": row.budget_max or 9999999,
                    "marques": list(row.marques) if row.marques else [],
                    "energies": list(row.energies) if row.energies else [],
                    "carrosseries": list(row.carrosseries) if row.carrosseries else [],
                    "gouvernorats": list(row.gouvernorats) if row.gouvernorats else [],
                    "kilometrage_max": row.kilometrage_max or 999999, "annee_min": row.annee_min or 0,
                    "notifications_actives": row.notifications_actives}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.put("/notification-preferences")
def save_notif_preferences(data: NotifPreferences, authorization: str = Header(None)):
    user_id = get_user_id_from_token(authorization)
    try:
        with engine.connect() as conn:
            existing = conn.execute(text("SELECT id FROM notification_preferences WHERE user_id = :uid"), {"uid": user_id}).fetchone()
            params = {"uid": user_id, "budget_min": data.budget_min, "budget_max": data.budget_max,
                      "marques": data.marques, "energies": data.energies, "carrosseries": data.carrosseries,
                      "gouvernorats": data.gouvernorats, "kilometrage_max": data.kilometrage_max,
                      "annee_min": data.annee_min, "notifications_actives": data.notifications_actives}
            if existing:
                conn.execute(text("""
                    UPDATE notification_preferences SET budget_min=:budget_min, budget_max=:budget_max,
                    marques=:marques, energies=:energies, carrosseries=:carrosseries, gouvernorats=:gouvernorats,
                    kilometrage_max=:kilometrage_max, annee_min=:annee_min,
                    notifications_actives=:notifications_actives, updated_at=NOW() WHERE user_id=:uid
                """), params)
            else:
                conn.execute(text("""
                    INSERT INTO notification_preferences (user_id, budget_min, budget_max, marques, energies,
                    carrosseries, gouvernorats, kilometrage_max, annee_min, notifications_actives)
                    VALUES (:uid, :budget_min, :budget_max, :marques, :energies, :carrosseries,
                    :gouvernorats, :kilometrage_max, :annee_min, :notifications_actives)
                """), params)
            conn.commit()
            return {"success": True, "message": "Préférences sauvegardées"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# ─── Schéma préférences ───────────────────────────────────────────────
class UserPreferences(BaseModel):
    marques:        Optional[list] = []
    carrosseries:   Optional[list] = []
    energies:       Optional[list] = []
    gouvernorats:   Optional[list] = []
    budget_min:     Optional[float] = 0
    budget_max:     Optional[float] = 999999
    km_max:         Optional[float] = 999999
    age_max:        Optional[int]   = 20
    notify_enabled: Optional[bool]  = True

# ─── GET préférences ──────────────────────────────────────────────────
@app.get("/preferences")
def get_preferences(authorization: str = Header(None)):
    user_id = get_user_id_from_token(authorization)
    try:
        with engine.connect() as conn:
            row = conn.execute(
                text("SELECT * FROM user_preferences WHERE user_id = :uid"),
                {"uid": user_id}
            ).fetchone()
            if not row:
                return {
                    "marques": [], "carrosseries": [], "energies": [],
                    "gouvernorats": [], "budget_min": 0, "budget_max": 999999,
                    "km_max": 999999, "age_max": 20, "notify_enabled": True,
                    "has_preferences": False,
                }
            return {
                "marques":        list(row.marques)      if row.marques      else [],
                "carrosseries":   list(row.carrosseries) if row.carrosseries else [],
                "energies":       list(row.energies)     if row.energies     else [],
                "gouvernorats":   list(row.gouvernorats) if row.gouvernorats else [],
                "budget_min":     row.budget_min or 0,
                "budget_max":     row.budget_max or 999999,
                "km_max":         row.km_max     or 999999,
                "age_max":        row.age_max    or 20,
                "notify_enabled": row.notify_enabled,
                "has_preferences": True,
            }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ─── SAVE préférences ─────────────────────────────────────────────────
@app.put("/preferences")
def save_preferences(data: UserPreferences, authorization: str = Header(None)):
    user_id = get_user_id_from_token(authorization)
    try:
        with engine.connect() as conn:
            existing = conn.execute(
                text("SELECT id FROM user_preferences WHERE user_id = :uid"),
                {"uid": user_id}
            ).fetchone()

            if existing:
                conn.execute(text("""
                    UPDATE user_preferences SET
                        marques        = :marques,
                        carrosseries   = :carrosseries,
                        energies       = :energies,
                        gouvernorats   = :gouvernorats,
                        budget_min     = :budget_min,
                        budget_max     = :budget_max,
                        km_max         = :km_max,
                        age_max        = :age_max,
                        notify_enabled = :notify_enabled,
                        updated_at     = NOW()
                    WHERE user_id = :uid
                """), {
                    "marques":        data.marques,
                    "carrosseries":   data.carrosseries,
                    "energies":       data.energies,
                    "gouvernorats":   data.gouvernorats,
                    "budget_min":     data.budget_min,
                    "budget_max":     data.budget_max,
                    "km_max":         data.km_max,
                    "age_max":        data.age_max,
                    "notify_enabled": data.notify_enabled,
                    "uid":            user_id,
                })
            else:
                conn.execute(text("""
                    INSERT INTO user_preferences
                        (user_id, marques, carrosseries, energies, gouvernorats,
                         budget_min, budget_max, km_max, age_max, notify_enabled)
                    VALUES
                        (:uid, :marques, :carrosseries, :energies, :gouvernorats,
                         :budget_min, :budget_max, :km_max, :age_max, :notify_enabled)
                """), {
                    "uid":            user_id,
                    "marques":        data.marques,
                    "carrosseries":   data.carrosseries,
                    "energies":       data.energies,
                    "gouvernorats":   data.gouvernorats,
                    "budget_min":     data.budget_min,
                    "budget_max":     data.budget_max,
                    "km_max":         data.km_max,
                    "age_max":        data.age_max,
                    "notify_enabled": data.notify_enabled,
                })
            conn.commit()
            return {"success": True, "message": "Preferences sauvegardees"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# ─── Run ──────────────────────────────────────────────────────────────
if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)