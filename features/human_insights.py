from flask import Blueprint, request, jsonify
import sqlite3
import datetime
from database import DB_PATH

human_insights_bp = Blueprint('human_insights', __name__)

# ── 初始化表 ──────────────────────────────────────────────────────────────────
def init_human_insights_table():
    """创建 human_insights 表（如不存在）"""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''
        CREATE TABLE IF NOT EXISTS human_insights (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            scope       TEXT    NOT NULL DEFAULT 'macro',
            -- scope: 'macro'=宏观/行业, 'stock'=特定股票
            symbol      TEXT,
            -- scope='stock' 时填股票代码，否则为 NULL
            content     TEXT    NOT NULL,
            -- 观点正文
            created_at  TEXT    NOT NULL,
            updated_at  TEXT    NOT NULL,
            is_active   INTEGER NOT NULL DEFAULT 1
            -- 1=生效中, 0=已归档（软删除）
        )
    ''')
    conn.commit()
    conn.close()


# ── 工具函数 ──────────────────────────────────────────────────────────────────
def get_active_insights():
    """
    获取所有生效中的持久观点，供 auto_trader 构建 Prompt 使用。
    返回 list[dict]
    """
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    c.execute('''
        SELECT id, scope, symbol, content, created_at, updated_at
        FROM human_insights
        WHERE is_active = 1
        ORDER BY scope DESC, created_at ASC
    ''')
    rows = [dict(r) for r in c.fetchall()]
    conn.close()
    return rows


def build_insights_prompt_block(active_insights, temp_note=None):
    """
    将持久观点 + 临时备注拼成 Prompt 区块文本。
    如果没有任何内容，返回空字符串。
    """
    lines = []

    if active_insights:
        lines.append("用户观点，仅作背景材料。")
        macro = [i for i in active_insights if i['scope'] == 'macro']
        stock = [i for i in active_insights if i['scope'] == 'stock']

        if macro:
            lines.append("▌ 宏观 / 行业观点：")
            for i in macro:
                lines.append(f"  • {i['content']}")
        if stock:
            lines.append("▌ 个股观点：")
            for i in stock:
                symbol_tag = f"[{i['symbol']}] " if i['symbol'] else ""
                lines.append(f"  • {symbol_tag}{i['content']}")

    if temp_note and temp_note.strip():
        lines.append("")
        lines.append("本次附加说明，仅作背景材料。")
        lines.append(f"  {temp_note.strip()}")

    if not lines:
        return ""

    return "\n".join(lines)


# ── API：获取所有观点（含已归档） ─────────────────────────────────────────────
@human_insights_bp.route('/api/insights', methods=['GET'])
def list_insights():
    include_archived = request.args.get('archived', 'false').lower() == 'true'
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    if include_archived:
        c.execute('SELECT * FROM human_insights ORDER BY is_active DESC, created_at DESC')
    else:
        c.execute('SELECT * FROM human_insights WHERE is_active=1 ORDER BY scope DESC, created_at ASC')
    rows = [dict(r) for r in c.fetchall()]
    conn.close()
    return jsonify({'insights': rows})


# ── API：新增观点 ──────────────────────────────────────────────────────────────
@human_insights_bp.route('/api/insights', methods=['POST'])
def add_insight():
    data = request.get_json()
    scope   = data.get('scope', 'macro')       # 'macro' | 'stock'
    symbol  = (data.get('symbol') or '').upper().strip() or None
    content = (data.get('content') or '').strip()

    if not content:
        return jsonify({'error': '观点内容不能为空'}), 400
    if scope == 'stock' and not symbol:
        return jsonify({'error': '个股观点需要填写股票代码'}), 400

    now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''
        INSERT INTO human_insights (scope, symbol, content, created_at, updated_at, is_active)
        VALUES (?, ?, ?, ?, ?, 1)
    ''', (scope, symbol, content, now, now))
    new_id = c.lastrowid
    conn.commit()
    conn.close()
    return jsonify({'success': True, 'id': new_id})


# ── API：更新观点内容 ──────────────────────────────────────────────────────────
@human_insights_bp.route('/api/insights/<int:insight_id>', methods=['PUT'])
def update_insight(insight_id):
    data = request.get_json()
    content = (data.get('content') or '').strip()
    symbol  = (data.get('symbol') or '').upper().strip() or None
    scope   = data.get('scope')

    if not content:
        return jsonify({'error': '观点内容不能为空'}), 400

    now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()

    fields, vals = ['content=?', 'updated_at=?'], [content, now]
    if scope:
        fields.append('scope=?'); vals.append(scope)
    if symbol is not None:
        fields.append('symbol=?'); vals.append(symbol)

    vals.append(insight_id)
    c.execute(f'UPDATE human_insights SET {", ".join(fields)} WHERE id=?', vals)
    conn.commit()
    conn.close()
    return jsonify({'success': True})


# ── API：归档（软删除）/ 恢复 ──────────────────────────────────────────────────
@human_insights_bp.route('/api/insights/<int:insight_id>/archive', methods=['POST'])
def archive_insight(insight_id):
    data   = request.get_json() or {}
    action = data.get('action', 'archive')   # 'archive' | 'restore'
    is_active = 0 if action == 'archive' else 1

    now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('UPDATE human_insights SET is_active=?, updated_at=? WHERE id=?',
              (is_active, now, insight_id))
    conn.commit()
    conn.close()
    return jsonify({'success': True})


# ── API：硬删除 ────────────────────────────────────────────────────────────────
@human_insights_bp.route('/api/insights/<int:insight_id>', methods=['DELETE'])
def delete_insight(insight_id):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('DELETE FROM human_insights WHERE id=?', (insight_id,))
    conn.commit()
    conn.close()
    return jsonify({'success': True})
