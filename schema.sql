CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY CHECK (id > 0),
    name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS slots (
    id INTEGER PRIMARY KEY,
    organizer_id INTEGER NOT NULL REFERENCES users(id),
    product TEXT NOT NULL,
    capacity INTEGER NOT NULL CHECK (capacity > 0),
    price INTEGER NOT NULL CHECK (price > 0),
    deadline INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'closed', 'finished')),
    expense INTEGER NOT NULL DEFAULT 0 CHECK (expense >= 0),
    reward INTEGER NOT NULL DEFAULT 0 CHECK (reward >= 0)
);

CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY,
    slot_id INTEGER NOT NULL REFERENCES slots(id),
    user_id INTEGER NOT NULL REFERENCES users(id),
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    canceled INTEGER NOT NULL DEFAULT 0 CHECK (canceled IN (0, 1)),
    expense INTEGER NOT NULL DEFAULT 0 CHECK (expense >= 0),
    reward INTEGER NOT NULL DEFAULT 0 CHECK (reward >= 0),
    UNIQUE (slot_id, user_id)
);

CREATE TABLE IF NOT EXISTS payments (
    id INTEGER PRIMARY KEY,
    order_id INTEGER NOT NULL REFERENCES orders(id),
    amount INTEGER NOT NULL CHECK (amount > 0),
    receipt TEXT NOT NULL UNIQUE,
    recorded_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS notices (
    id INTEGER PRIMARY KEY,
    slot_id INTEGER NOT NULL REFERENCES slots(id),
    user_id INTEGER NOT NULL REFERENCES users(id),
    status TEXT NOT NULL CHECK (status IN ('closed', 'finished')),
    delivered INTEGER NOT NULL DEFAULT 0 CHECK (delivered IN (0, 1)),
    UNIQUE (slot_id, user_id, status)
);

CREATE INDEX IF NOT EXISTS orders_by_user ON orders(user_id);
CREATE INDEX IF NOT EXISTS payments_by_order ON payments(order_id);
CREATE INDEX IF NOT EXISTS notices_pending ON notices(delivered, id);
