"""Prints tables/columns/FKs/row counts of the database that DATABASE_URL points to (local dev DB only)."""
import sqlalchemy as sa
import app as m
with m.app.app_context():
    insp = sa.inspect(m.db.engine)
    for t in sorted(insp.get_table_names()):
        cols = [c["name"] + ":" + str(c["type"]).split("(")[0].lower() for c in insp.get_columns(t)]
        n = m.db.session.execute(sa.text('SELECT COUNT(*) FROM "%s"' % t)).scalar()
        print(f"{t:24s} rows={n:<3d} cols={len(cols):<2d} {', '.join(cols)[:150]}")
    print("FKs:", sorted({(t, fk["referred_table"]) for t in insp.get_table_names() for fk in insp.get_foreign_keys(t)}))
