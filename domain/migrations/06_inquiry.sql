-- 询价单（跨语水波纹纸全量检索、配货、晚到成交与复核对账）
CREATE TABLE IF NOT EXISTS inquiry_orders (
    inquiry TEXT PRIMARY KEY,
    language TEXT NOT NULL DEFAULT 'fr',
    phrase TEXT NOT NULL,
    texture TEXT REFERENCES textures(texture),
    policy TEXT NOT NULL DEFAULT 'first-fit',
    requested INTEGER NOT NULL CHECK(requested>0),
    allocated INTEGER NOT NULL CHECK(allocated>=0),
    total_sheets INTEGER NOT NULL DEFAULT 0,
    sku_count INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','reconciled','closed','cancelled')),
    revision INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS inquiry_lines (
    inquiry TEXT NOT NULL REFERENCES inquiry_orders(inquiry) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    sheet TEXT NOT NULL REFERENCES sheets(sheet),
    maker TEXT NOT NULL,
    region TEXT NOT NULL,
    channel TEXT NOT NULL DEFAULT 'catalog',
    planned_qty INTEGER NOT NULL CHECK(planned_qty>0),
    stock_at_selection INTEGER NOT NULL CHECK(stock_at_selection>=0),
    score REAL,
    term TEXT,
    PRIMARY KEY (inquiry, position),
    UNIQUE (inquiry, sheet)
);

CREATE TABLE IF NOT EXISTS inquiry_suppliers (
    maker TEXT PRIMARY KEY,
    channel TEXT NOT NULL CHECK(channel IN ('ship','pickup','catalog')),
    label TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS deal_records (
    deal TEXT PRIMARY KEY,
    sheet TEXT NOT NULL REFERENCES sheets(sheet),
    qty INTEGER NOT NULL CHECK(qty>0),
    kind TEXT NOT NULL DEFAULT 'late',
    note TEXT NOT NULL DEFAULT '',
    revision INTEGER NOT NULL DEFAULT 1,
    arrived_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- 复核对账结果按“原单 + 货号”唯一：重试只覆盖同一缺口，不重复计缺。
CREATE TABLE IF NOT EXISTS inquiry_shortages (
    inquiry TEXT NOT NULL REFERENCES inquiry_orders(inquiry) ON DELETE CASCADE,
    sheet TEXT NOT NULL REFERENCES sheets(sheet),
    position INTEGER NOT NULL DEFAULT 0,
    planned_qty INTEGER NOT NULL,
    current_stock INTEGER NOT NULL,
    missing_qty INTEGER NOT NULL CHECK(missing_qty>=0),
    channel TEXT NOT NULL DEFAULT 'catalog',
    reviewed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (inquiry, sheet)
);

CREATE TABLE IF NOT EXISTS inquiry_reviews (
    inquiry TEXT PRIMARY KEY REFERENCES inquiry_orders(inquiry) ON DELETE CASCADE,
    review_count INTEGER NOT NULL DEFAULT 0,
    shortage_lines INTEGER NOT NULL DEFAULT 0,
    shortage_total INTEGER NOT NULL DEFAULT 0,
    revision INTEGER NOT NULL DEFAULT 1,
    reviewed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_inquiry_lines_sheet ON inquiry_lines(sheet);
CREATE INDEX IF NOT EXISTS idx_sheets_texture_live ON sheets(texture, state, stock);
CREATE INDEX IF NOT EXISTS idx_deal_records_sheet ON deal_records(sheet);
CREATE INDEX IF NOT EXISTS idx_inquiry_shortages_inquiry ON inquiry_shortages(inquiry);
