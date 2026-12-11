"""Projektdokumente als eigenständiges, druckbares HTML (alle Inhalte werden escaped)."""
from __future__ import annotations

import datetime as dt
import html

CSS = ("body{font-family:Segoe UI,Arial,sans-serif;max-width:900px;margin:2rem auto;color:#1f2933;font-size:14px}"
       "h1{font-size:22px;border-bottom:3px solid #0b5cad;padding-bottom:.4rem}h2{font-size:16px;margin-top:1.6rem;"
       "color:#0b5cad}table{border-collapse:collapse;width:100%;margin:.5rem 0}th,td{border:1px solid #cbd2d9;"
       "padding:4px 6px;text-align:left;vertical-align:top}th{background:#f0f4f8}td.n{text-align:right}"
       ".meta td:first-child{width:30%;font-weight:600}.ki{background:#fff7e6;border:1px solid #f0b429;padding:6px}"
       ".sig{display:flex;gap:3rem;margin-top:3rem}.sig div{flex:1;border-top:1px solid #333;padding-top:4px}"
       "footer{margin-top:2rem;font-size:11px;color:#7b8794}")


def e(x) -> str:
    return html.escape("" if x is None else str(x))


def money(v) -> str:
    try:
        return f"{float(v):,.2f} €".replace(",", "X").replace(".", ",").replace("X", ".")
    except (TypeError, ValueError):
        return e(v)


def kv(d: dict) -> str:
    return "<table class='meta'>" + "".join(f"<tr><td>{e(k)}</td><td>{e(v)}</td></tr>" for k, v in d.items()) + "</table>"


def table(headers: list[str], rows: list[list], numeric: set[int] = frozenset()) -> str:
    if not rows:
        return "<p><em>keine Einträge</em></p>"
    h = "".join(f"<th>{e(x)}</th>" for x in headers)
    body = "".join("<tr>" + "".join(f"<td class='n'>{e(c)}</td>" if i in numeric else f"<td>{e(c)}</td>"
                                    for i, c in enumerate(r)) + "</tr>" for r in rows)
    return f"<table><tr>{h}</tr>{body}</table>"


def items_table(items: list[dict], with_price: bool = True) -> str:
    rows = []
    for i in items:
        r = [i.get("pos", ""), i.get("artikel", ""), i.get("text", ""), f"{i.get('menge', 0):g} {i.get('einheit', '')}"]
        if with_price:
            r += [money(i.get("preis", 0)), money(i.get("menge", 0) * i.get("preis", 0))]
        rows.append(r)
    hdr = ["Pos", "Artikel", "Bezeichnung", "Menge"] + (["Einzelpreis", "Gesamt"] if with_price else [])
    total = sum(i.get("menge", 0) * i.get("preis", 0) for i in items)
    return table(hdr, rows, {3, 4, 5}) + (f"<p style='text-align:right'><b>Summe netto: {money(total)}</b></p>"
                                          if with_price else "")


def para(text: str) -> str:
    return "".join(f"<p>{e(line)}</p>" if line.strip() else "" for line in (text or "").split("\n"))


def render(title: str, project: dict, body: str, company: str = "", ai_generated: bool = False) -> str:
    head = kv({"Projekt": f"{project['number']} – {project['title']}", "Kunde": project["customer"],
               "Datum": dt.date.today().strftime("%d.%m.%Y")})
    ki = ("<p class='ki'>Hinweis: Teile dieses Dokuments wurden mit KI-Unterstützung entworfen und vor der "
          "Freigabe durch einen Menschen geprüft.</p>") if ai_generated else ""
    return (f"<!DOCTYPE html><html lang='de'><head><meta charset='utf-8'><title>{e(title)}</title>"
            f"<style>{CSS}</style></head><body><h1>{e(title)}</h1>{head}{ki}{body}"
            f"<footer>{e(company)} · erstellt mit ProjektHub · {dt.datetime.now():%d.%m.%Y %H:%M}</footer></body></html>")


def signatures(*names: str) -> str:
    return "<div class='sig'>" + "".join(f"<div>{e(n)}</div>" for n in names) + "</div>"
