"""
database.py — 共享数据库基础设施
所有模块通过此文件访问数据库，保持连接配置统一
"""

import os
import sqlite3
from flask import g

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# A missing account must never expose a private simulation as the public demo.
_PRIVATE = bool(os.environ.get('WEB_USERNAME') and os.environ.get('WEB_PASSWORD'))
DB_PATH = os.path.join(BASE_DIR, 'stock_simulator.db' if _PRIVATE else 'flux_demo.db')
INITIAL_CASH = 100_000.0


def get_db():
    """获取当前请求的数据库连接（Flask 请求上下文内使用）"""
    if 'db' not in g:
        g.db = sqlite3.connect(DB_PATH, timeout=30)
        g.db.row_factory = sqlite3.Row
        g.db.execute('PRAGMA journal_mode=WAL')
    return g.db


def get_db_conn():
    """获取独立数据库连接（后台线程、脚本等请求上下文外使用）"""
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA journal_mode=WAL')
    return conn
