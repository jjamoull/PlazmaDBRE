#!/usr/bin/env python3
"""
scan_db_access.py - Repère les accès à la BD (fichier + ligne) et les jointures / FK dans un dépôt
contenant des rapports Jasper (.jrxml) et des scripts (Java, Groovy, Python, shell, SQL...).

Installation : pip install sqlglot            (+ sqlalchemy et un driver si tu utilises --db-url)

Exemples :
  python3 scan_db_access.py /chemin/du/depot
  python3 scan_db_access.py /chemin/du/depot --dialect postgres --db-url "postgresql+psycopg2://u:p@host/bd" --schema public

Sorties (dans le dossier --out, défaut out_fk) :
  1_acces_bd.csv       un accès à la BD par ligne : fichier, ligne, type, tables, requête
  2_jointures.csv      une jointure par ligne : fichier, ligne, table, colonne, table cible, colonne cible, statut
  3_fk_resume.csv      les relations uniques (FK) avec le nombre d'occurrences et le statut
"""
import argparse
import csv
import html
import os
import re
from collections import defaultdict

import sqlglot
from sqlglot import exp

SKIP_DIRS = {".git", "node_modules", "target", "build", "dist", "__pycache__", ".idea"}
CODE_EXT = {".java", ".groovy", ".kt", ".scala", ".cs", ".py", ".sh", ".sql", ".js", ".ts", ".php"}
DQ_ONLY_EXT = {".java", ".groovy", ".kt", ".scala", ".cs"}
RAW_EXT = {".sql", ".sh"}
TRIPLE_EXT = {".py", ".groovy", ".kt", ".scala", ".java"}

KW = r"(select|insert|update|delete|merge|with)\b"
START_Q = re.compile(r"[\"']\s*" + KW, re.I)
START_RAW = re.compile(r"^\s*" + KW, re.I)
CALL = re.compile(
    r"\b(getConnection|createStatement|prepareStatement|prepareCall|executeQuery|executeUpdate|"
    r"executeBatch|cursor\.execute|fillReport|JdbcTemplate|jdbcTemplate|createNativeQuery|"
    r"createQuery|queryForList|queryForObject|psycopg2\.connect|mysql\.connector|cx_Oracle)\b"
)
LIT_DQ = re.compile(r'"((?:[^"\\]|\\.)*)"()')
LIT_ANY = re.compile(r'"((?:[^"\\]|\\.)*)"|\'((?:[^\'\\]|\\.)*)\'')
TRIPLE = re.compile(r'("""|\'\'\')(.*?)\1', re.S)
JRXML_Q = re.compile(r"<queryString[^>]*>(.*?)</queryString>", re.S | re.I)


def literals(line, ext):
    pat = LIT_DQ if ext in DQ_ONLY_EXT else LIT_ANY
    return [next(g for g in m.groups() if g is not None) for m in pat.finditer(line)]


def clean_sql(sql):
    sql = re.sub(r"\$[PFVX]!?\{[^}]*\}", "1", sql)       # paramètres Jasper
    sql = re.sub(r"[$#]\{[^}]*\}", "1", sql)             # ${var} / #{var}
    sql = re.sub(r"%\([^)]*\)s|%s", "?", sql)            # paramètres Python
    sql = re.sub(r"--[^\n]*", " ", sql)
    sql = re.sub(r"\s+", " ", sql).strip().rstrip(";")
    return sql


def analyze(sql, dialect):
    """Retourne (type, tables, jointures) ou None si la requête n'est pas parsable."""
    try:
        tree = sqlglot.parse_one(clean_sql(sql), read=dialect)
    except Exception:
        return None
    if tree is None:
        return None
    ctes = {c.alias.lower() for c in tree.find_all(exp.CTE)}
    amap, tables = {}, set()
    for t in tree.find_all(exp.Table):
        name = t.name.lower()
        if not name or name in ctes:
            continue
        tables.add(name)
        amap[(t.alias or t.name).lower()] = name
        amap.setdefault(name, name)
    joins = []
    for eq in tree.find_all(exp.EQ):
        l, r = eq.left, eq.right
        if isinstance(l, exp.Column) and isinstance(r, exp.Column) and l.table and r.table:
            lt = amap.get(l.table.lower(), "?" + l.table.lower())
            rt = amap.get(r.table.lower(), "?" + r.table.lower())
            a, b = (lt, l.name.lower()), (rt, r.name.lower())
            if a != b:
                joins.append(a + b)
    return tree.key.upper(), sorted(tables), joins


def scan_jrxml(text):
    out = []
    for m in JRXML_Q.finditer(text):
        body = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", m.group(1), flags=re.S)
        body = html.unescape(body).strip()
        if body:
            out.append((text.count("\n", 0, m.start()) + 1, body))
    return out, []


def scan_code(text, ext):
    lines = text.splitlines()
    stmts, calls, done = [], [], set()

    if ext in TRIPLE_EXT:
        for m in TRIPLE.finditer(text):
            if START_RAW.match(m.group(2)):
                ln = text.count("\n", 0, m.start()) + 1
                stmts.append((ln, m.group(2)))
                done.update(range(ln, ln + m.group(2).count("\n") + 1))

    i = 0
    while i < len(lines):
        ln = lines[i]
        if CALL.search(ln):
            calls.append((i + 1, ln.strip()[:200]))
        if (i + 1) in done:
            i += 1
            continue
        if ext in RAW_EXT and START_RAW.match(ln):
            j, buf = i, []
            while j < len(lines) and j - i < 200:
                buf.append(lines[j])
                if ";" in lines[j]:
                    break
                j += 1
            stmts.append((i + 1, "\n".join(buf)))
            i = j + 1
            continue
        if START_Q.search(ln):
            lits = literals(ln, ext)
            idx = next((k for k, s in enumerate(lits) if START_RAW.match(s)), None)
            if idx is not None:
                pieces, j = lits[idx:], i + 1
                while j < len(lines) and j - i < 60:
                    nxt = literals(lines[j], ext)
                    if nxt:
                        pieces += nxt
                    elif not lines[j].strip().startswith("+"):
                        break
                    j += 1
                stmts.append((i + 1, " ".join(pieces)))
                i = j
                continue
        i += 1
    return stmts, calls


def load_db(url, schema):
    from sqlalchemy import create_engine, inspect
    insp = inspect(create_engine(url))
    fks, pks, tables = set(), {}, set()
    for t in insp.get_table_names(schema=schema):
        tables.add(t.lower())
        pk = insp.get_pk_constraint(t, schema=schema).get("constrained_columns", [])
        if len(pk) == 1:
            pks[t.lower()] = pk[0].lower()
        for fk in insp.get_foreign_keys(t, schema=schema):
            for c, rc in zip(fk["constrained_columns"], fk["referred_columns"]):
                fks.add(((t.lower(), c.lower()), (fk["referred_table"].lower(), rc.lower())))
    return fks, pks, tables


def orient(j, pks):
    t1, c1, t2, c2 = j
    if pks.get(t1) == c1 and pks.get(t2) != c2:
        return t2, c2, t1, c1
    return j


def status(j, db):
    if any(j[k].startswith("?") for k in (0, 2)):
        return "non résolue (alias de sous-requête)"
    if db is None:
        return "non vérifiée (pas de --db-url)"
    fks, _, tables = db
    if j[0] not in tables or j[2] not in tables:
        return "table inconnue de la BD"
    if ((j[0], j[1]), (j[2], j[3])) in fks or ((j[2], j[3]), (j[0], j[1])) in fks:
        return "FK déclarée"
    return "FK implicite (utilisée dans le code)"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("root", help="Dossier racine du dépôt à analyser")
    ap.add_argument("--out", default="out_fk")
    ap.add_argument("--dialect", default=None, help="postgres, mysql, oracle, tsql, sqlite...")
    ap.add_argument("--db-url", default=None, help="URL SQLAlchemy pour comparer avec les FK déclarées")
    ap.add_argument("--schema", default=None)
    args = ap.parse_args()

    db = load_db(args.db_url, args.schema) if args.db_url else None
    pks = db[1] if db else {}
    os.makedirs(args.out, exist_ok=True)

    accesses, joins_rows = [], []
    nfiles = 0
    for dirpath, dirnames, filenames in os.walk(args.root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for fn in filenames:
            ext = os.path.splitext(fn)[1].lower()
            if ext != ".jrxml" and ext not in CODE_EXT:
                continue
            path = os.path.join(dirpath, fn)
            rel = os.path.relpath(path, args.root)
            try:
                with open(path, encoding="utf-8", errors="replace") as f:
                    text = f.read()
            except OSError:
                continue
            nfiles += 1
            stmts, calls = scan_jrxml(text) if ext == ".jrxml" else scan_code(text, ext)

            for ln, sql in stmts:
                res = analyze(sql, args.dialect)
                one_line = re.sub(r"\s+", " ", sql).strip()[:2000]
                if res is None:
                    accesses.append((rel, ln, "NON PARSÉ (à relire)", "", one_line))
                    continue
                kind, tables, joins = res
                accesses.append((rel, ln, kind, ", ".join(tables), one_line))
                seen = set()
                for j in joins:
                    j = orient(j, pks)
                    if j in seen:
                        continue
                    seen.add(j)
                    joins_rows.append((rel, ln) + j + (status(j, db),))
            for ln, code in calls:
                accesses.append((rel, ln, "APPEL_JDBC/API", "", code))

    accesses.sort(key=lambda r: (r[0], r[1]))
    joins_rows.sort(key=lambda r: (r[0], r[1]))

    with open(os.path.join(args.out, "1_acces_bd.csv"), "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["fichier", "ligne", "type", "tables", "requete"])
        w.writerows(accesses)

    with open(os.path.join(args.out, "2_jointures.csv"), "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["fichier", "ligne", "table", "colonne", "table_cible", "colonne_cible", "statut"])
        w.writerows(joins_rows)

    groups = defaultdict(lambda: {"n": 0, "files": set(), "status": ""})
    for rel, ln, t, c, tt, tc, st in joins_rows:
        g = groups[(t, c, tt, tc)]
        g["n"] += 1
        g["status"] = st
        if len(g["files"]) < 5:
            g["files"].add(f"{rel}:{ln}")
    with open(os.path.join(args.out, "3_fk_resume.csv"), "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["table", "colonne", "table_cible", "colonne_cible", "occurrences", "statut", "exemples"])
        for k, g in sorted(groups.items(), key=lambda kv: -kv[1]["n"]):
            w.writerow(list(k) + [g["n"], g["status"], " | ".join(sorted(g["files"]))])

    unparsed = sum(1 for a in accesses if a[2].startswith("NON PARSÉ"))
    print(f"{nfiles} fichiers analysés, {len(accesses)} accès BD, {len(joins_rows)} jointures, "
          f"{len(groups)} relations uniques, {unparsed} requêtes non parsées (à relire à la main).")
    print(f"Résultats dans : {args.out}/")


if __name__ == "__main__":
    main()
