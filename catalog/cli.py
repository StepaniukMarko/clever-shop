"""`flask catalog seed-taxonomy` -- idempotent, dry-run by default. Creates ONLY the approved
categories and size scales. It never creates products, brands, colors, variants or stock."""
import click
from flask.cli import AppGroup

from .keys import normalize_key
from .taxonomy import SIZE_SCALES, TAXONOMY


def register(app, db, Category, m):
    group = AppGroup("catalog", help="Catalog maintenance commands.")

    @group.command("seed-taxonomy")
    @click.option("--apply", "apply_", is_flag=True, help="Write changes (default: dry-run, writes nothing).")
    def seed_taxonomy(apply_):
        report = run_seed(db, Category, m, apply_)
        for line in report["log"]:
            click.echo(line)
        click.echo(f"{'APPLIED' if apply_ else 'DRY-RUN (nothing written)'}: "
                   f"create={report['created']} reuse={report['reused']} fill={report['filled']}")

    app.cli.add_command(group)


def run_seed(db, Category, m, apply_):
    log, created, reused, filled = [], 0, 0, 0
    try:
        scales = {}
        for code, name, labels in SIZE_SCALES:
            sc = m.SizeScale.query.filter_by(code=code).first()
            if sc is None:
                sc = m.SizeScale(code=code, name=name)
                db.session.add(sc)
                created += 1
                log.append(f"+ size scale {code} ({len(labels)} values)")
            else:
                reused += 1
            db.session.flush()
            have = {v.label_key for v in sc.values}
            for pos, label in enumerate(labels):
                if normalize_key(label) not in have:
                    db.session.add(m.SizeValue(scale_id=sc.id, label=label, label_key=normalize_key(label), position=pos))
                    created += 1
            scales[code] = sc
        db.session.flush()

        for root_name, root_slug, children in TAXONOMY:
            root = Category.query.filter(Category.parent_id.is_(None), Category.name_key == normalize_key(root_name)).first()
            if root is None:
                root = Category(name=root_name, slug=root_slug, position=0)
                db.session.add(root)
                db.session.flush()
                created += 1
                log.append(f"+ root {root_name}")
            else:
                reused += 1
                if not root.slug and not Category.query.filter_by(slug=root_slug).first():
                    root.slug = root_slug
                    filled += 1
                log.append(f"= root {root_name} (existing id={root.id} reused)")
            for pos, (cname, cslug, sc, lsc) in enumerate(children, 1):
                child = Category.query.filter_by(parent_id=root.id, name_key=normalize_key(cname)).first()
                if child is None:
                    db.session.add(Category(name=cname, slug=cslug, parent_id=root.id, position=pos,
                                            size_scale_id=scales[sc].id if sc else None,
                                            length_scale_id=scales[lsc].id if lsc else None))
                    created += 1
                    log.append(f"  + {root_name} / {cname}")
                else:
                    reused += 1
                    for attr, val in (("size_scale_id", scales[sc].id if sc else None),
                                      ("length_scale_id", scales[lsc].id if lsc else None)):
                        if getattr(child, attr) is None and val is not None:   # never overwrite
                            setattr(child, attr, val)
                            filled += 1
                    log.append(f"  = {root_name} / {cname} (exists)")
                db.session.flush()
        if apply_:
            db.session.commit()
        else:
            db.session.rollback()
    except Exception:
        db.session.rollback()
        raise
    return {"log": log, "created": created, "reused": reused, "filled": filled}
