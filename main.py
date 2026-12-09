from contextlib import asynccontextmanager
import os
from pathlib import Path
import csv
import io
import sqlite3
from typing import Optional

from fastapi import FastAPI, HTTPException, Query, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DB_PATH = Path(os.environ.get("SHOP_DB_PATH", str(BASE_DIR / "shop.db")))


def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with get_db() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS product (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                price INTEGER NOT NULL CHECK(price > 0),
                stock INTEGER NOT NULL CHECK(stock > 0),
                description TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER NOT NULL REFERENCES product(id),
                buyer_name TEXT NOT NULL,
                buyer_phone TEXT NOT NULL,
                quantity INTEGER NOT NULL CHECK(quantity > 0),
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    yield


app = FastAPI(title="小店商品目錄與庫存管理", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/", include_in_schema=False)
@app.get("/index.html", include_in_schema=False)
def customer_page():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/admin.html", include_in_schema=False)
def admin_page():
    return RedirectResponse(url="/#admin", status_code=307)


@app.get("/manifest.json", include_in_schema=False)
def app_manifest():
    return FileResponse(STATIC_DIR / "manifest.json", media_type="application/manifest+json")


@app.get("/sw.js", include_in_schema=False)
def service_worker():
    return FileResponse(
        STATIC_DIR / "sw.js",
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
    )


@app.get("/icon.svg", include_in_schema=False)
def app_icon_svg():
    return FileResponse(STATIC_DIR / "icon.svg", media_type="image/svg+xml")


@app.get("/icon-192.png", include_in_schema=False)
def app_icon_192():
    return FileResponse(STATIC_DIR / "icon-192.png", media_type="image/png")


@app.get("/icon-512.png", include_in_schema=False)
def app_icon_512():
    return FileResponse(STATIC_DIR / "icon-512.png", media_type="image/png")


@app.get("/health", include_in_schema=False)
def health_check():
    with get_db() as conn:
        conn.execute("SELECT 1")
    return {"status": "ok"}


class ProductIn(BaseModel):
    title: str
    price: int
    stock: int
    description: Optional[str] = ""


class OrderIn(BaseModel):
    product_id: int
    buyer_name: str
    buyer_phone: str
    quantity: int


@app.get("/products")
def list_products():
    with get_db() as conn:
        rows = conn.execute("""
            SELECT p.id, p.title, p.price, p.stock, p.description, p.created_at,
                   p.stock - COALESCE(SUM(o.quantity), 0) AS remaining_stock
            FROM product p LEFT JOIN orders o ON o.product_id = p.id
            GROUP BY p.id ORDER BY p.id DESC
        """).fetchall()
        return [dict(row) for row in rows]


@app.post("/products", status_code=201)
def create_product(data: ProductIn):
    title = data.title.strip()
    if not title or data.price <= 0 or data.stock <= 0:
        raise HTTPException(400, "商品名稱不可空白，價格與總庫存必須大於 0")
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO product(title, price, stock, description) VALUES (?, ?, ?, ?)",
            (title, data.price, data.stock, (data.description or "").strip()),
        )
        row = conn.execute("SELECT * FROM product WHERE id = ?", (cur.lastrowid,)).fetchone()
        result = dict(row)
        result["remaining_stock"] = result["stock"]
        return result


@app.post("/orders", status_code=201)
def create_order(data: OrderIn):
    name, phone = data.buyer_name.strip(), data.buyer_phone.strip()
    if not name or not phone or data.quantity <= 0:
        raise HTTPException(400, "請填寫完整的收件與聯絡資訊")

    # BEGIN IMMEDIATE serializes concurrent purchases before checking stock.
    conn = get_db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        product = conn.execute("SELECT id, stock FROM product WHERE id = ?", (data.product_id,)).fetchone()
        if product is None:
            raise HTTPException(404, "找不到此商品")
        existing = conn.execute(
            "SELECT 1 FROM orders WHERE product_id = ? AND buyer_phone = ? LIMIT 1",
            (data.product_id, phone),
        ).fetchone()
        if existing:
            raise HTTPException(409, "您已經購買過此限量商品")
        sold = conn.execute(
            "SELECT COALESCE(SUM(quantity), 0) FROM orders WHERE product_id = ?",
            (data.product_id,),
        ).fetchone()[0]
        remaining = product["stock"] - sold
        if remaining <= 0:
            raise HTTPException(409, "商品已完售，無法購買")
        if data.quantity > remaining:
            raise HTTPException(409, "庫存不足")
        cur = conn.execute(
            "INSERT INTO orders(product_id, buyer_name, buyer_phone, quantity) VALUES (?, ?, ?, ?)",
            (data.product_id, name, phone, data.quantity),
        )
        conn.commit()
        return {"message": "訂單成立", "order_id": cur.lastrowid}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@app.get("/orders")
def list_customer_orders(phone: str = Query(..., min_length=1)):
    with get_db() as conn:
        rows = conn.execute("""
            SELECT o.id, o.product_id, p.title AS product_title, p.price,
                   o.buyer_name, o.buyer_phone, o.quantity, o.created_at
            FROM orders o JOIN product p ON p.id = o.product_id
            WHERE o.buyer_phone = ? ORDER BY o.created_at DESC, o.id DESC
        """, (phone.strip(),)).fetchall()
        return [dict(row) for row in rows]


@app.delete("/orders/{order_id}")
def cancel_order(order_id: int):
    with get_db() as conn:
        cur = conn.execute("DELETE FROM orders WHERE id = ?", (order_id,))
        if cur.rowcount == 0:
            raise HTTPException(404, "找不到此訂單")
        return {"message": "訂單已取消"}


@app.get("/products/{product_id}/orders")
def list_product_orders(product_id: int):
    with get_db() as conn:
        if conn.execute("SELECT 1 FROM product WHERE id = ?", (product_id,)).fetchone() is None:
            raise HTTPException(404, "找不到此商品")
        rows = conn.execute("""
            SELECT buyer_name, buyer_phone, quantity, created_at
            FROM orders WHERE product_id = ? ORDER BY created_at DESC, id DESC
        """, (product_id,)).fetchall()
        return [dict(row) for row in rows]


@app.get("/orders.csv")
def export_orders():
    with get_db() as conn:
        rows = conn.execute("""
            SELECT o.id, p.title AS product_title, o.buyer_name, o.buyer_phone,
                   o.quantity, p.price, o.created_at
            FROM orders o JOIN product p ON p.id = o.product_id
            ORDER BY o.created_at DESC, o.id DESC
        """).fetchall()
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(["訂單編號", "商品名稱", "購買人", "手機", "數量", "單價", "下單時間"])
    for row in rows:
        writer.writerow(list(row))
    content = "\ufeff" + output.getvalue()
    return Response(content, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": "attachment; filename=orders.csv"})
