#!/usr/bin/env python3
"""
viewer.py — servidor de visualização para os recursos extraídos.

Uso:
    pip install flask
    python viewer.py --recursos ./recursos --port 5000
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

from flask import Flask, abort, jsonify, render_template_string, request, send_file, send_from_directory, url_for

POR_PAGINA = 120
PRIMEIRO = ("cenarios", "personagens", "modelos", "animacoes")
AQUI = Path(__file__).resolve().parent
THREE = AQUI / "ferramentas" / "three"
VISOR_JS = (AQUI / "visor3d.js").read_bytes()  # lido junto com o HTML abaixo: um depende do outro
ABAS_3D = {"cenarios": "Cenários montados", "personagens": "Personagens", "modelos": "Modelos", "animacoes": "Animações"}
RE_VR = re.compile(r"^(vr|.+[a-z_ -]vr|.+VR)(_data)?$", re.I)
RE_DESKTOP = re.compile(r"^(desktop|flat|nonvr|non-vr)$", re.I)

# O tipo detectado pelo extrator manda, não a extensão (que pode mentir).
MIME = {
    "png": "image/png", "jpg": "image/jpeg", "gif": "image/gif", "webp": "image/webp", "bmp": "image/bmp",
    "mp3": "audio/mpeg", "ogg": "audio/ogg", "wav": "audio/wav", "flac": "audio/flac", "m4a": "audio/mp4",
    "mp4": "video/mp4", "webm": "video/webm", "mov": "video/quicktime",
    "texto": "text/plain", "personagem": "application/json",
}


def preview_de(item: dict) -> str:
    if item["tipo"] in ("glb", "obj", "personagem"):
        return "3d"
    grupo = MIME.get(item["tipo"], "").split("/")[0]
    return grupo if grupo in ("image", "audio", "video") else "link"


def separar_versoes(itens: list[dict]) -> bool:
    """Marca cada item como 'vr', 'desktop' ou '' (comum) pelas pastas de origem. True se há as duas versões."""
    for i in itens:
        i["versao"] = ""
        for pasta in re.split(r"/|::", i["origem"])[:-1][:2]:  # mais fundo é plugin, não a versão
            if RE_DESKTOP.match(pasta):
                i["versao"] = "desktop"
                break
            if RE_VR.match(pasta) and "plugin" not in i["origem"].lower():
                i["versao"] = "vr"
                break
    raizes = {i["origem"].split("/")[0] for i in itens if i["versao"] == "vr"}
    if not raizes:
        return False
    if not any(i["versao"] == "desktop" for i in itens):
        # Ex.: TheForest_Data ao lado de TheForestVR_Data: a pasta irmã sem "VR" é a versão desktop.
        irmas = {re.sub("vr", "", r, flags=re.I).lower() for r in raizes}
        unity = any(r.lower().endswith("_data") for r in raizes)
        for i in itens:
            pasta = i["origem"].split("/")[0].lower()
            if not i["versao"] and "/" in i["origem"] and (pasta in irmas or unity and pasta.endswith("_data")):
                i["versao"] = "desktop"
    return any(i["versao"] == "desktop" for i in itens)


def ordem(cid: str, total: int) -> tuple:
    return (PRIMEIRO.index(cid), 0) if cid in PRIMEIRO else (len(PRIMEIRO), -total)


def quantos(itens: list[dict]) -> int:
    return sum(i.get("total", 1) for i in itens)  # um arquivo de funções tem várias


def tamanho_legivel(n: float) -> str:
    for u in ("B", "KB", "MB"):
        if n < 1024:
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024
    return f"{n:.1f} GB"


def build_app(raiz: Path, titulo: str = "Recursos") -> Flask:
    app = Flask(__name__)
    raiz = raiz.resolve()
    if os.name == "nt":
        raiz = Path("\\\\?\\" + str(raiz))  # caminhos com mais de 260 caracteres
    app.add_template_filter(preview_de, "preview")
    app.add_template_filter(tamanho_legivel, "tamanho")
    cache: dict = {"mtime": None}
    lidas: dict = {}

    def manifest() -> dict:
        f = raiz / "manifest.json"
        if not f.exists():
            abort(503, "manifest.json não encontrado; rode o extrator.py")
        mtime = f.stat().st_mtime_ns
        if cache["mtime"] != mtime:
            m = json.loads(f.read_text(encoding="utf-8"))
            tipos = {i["rel"]: i["tipo"] for c in m["categorias"].values() for i in c["itens"]}
            itens = [i for c in m["categorias"].values() for i in c["itens"]]
            cache.update(mtime=mtime, dados=m, tipos=tipos, vr=separar_versoes(itens),
                         por_rel={i["rel"]: i for i in itens})
        return cache["dados"]

    def versao() -> str | None:
        """Aba escolhida, ou None se o jogo não tem as versões desktop e VR."""
        manifest()
        return ("vr" if request.args.get("v") == "vr" else "desktop") if cache["vr"] else None

    def categorias() -> dict[str, dict]:
        v = versao()
        r = {k: {**c, "itens": [i for i in c["itens"] if not v or i["versao"] in ("", v)]}
             for k, c in manifest()["categorias"].items()}
        return {k: c for k, c in r.items() if c["itens"]}

    @app.context_processor
    def _menu():
        v = versao()

        def ir(destino, **kw):
            return url_for(destino, **({"v": v} if v else {}), **kw)
        totais = {k: len(c["itens"]) for k, c in categorias().items()}
        abas = [(k, nome, totais[k]) for k, nome in ABAS_3D.items() if k in totais]
        return {"titulo": titulo, "v": v, "ir": ir, "abas3d": abas if len(abas) > 1 else [], "menu": [
            {"id": k, "label": c["label"], "total": quantos(c["itens"])}
            for k, c in sorted(categorias().items(), key=lambda x: ordem(x[0], len(x[1]["itens"])))]}

    @app.route("/")
    def home():
        m = manifest()
        cats = [{
            "id": cid, "label": c["label"], "icon": c["icon"], "total": quantos(c["itens"]),
            "amostra": [i for i in c["itens"] if preview_de(i) == "image"][:5],
        } for cid, c in categorias().items()]
        cats.sort(key=lambda c: ordem(c["id"], c["total"]))
        return render_template_string(HOME, categorias=cats, total=sum(len(c["itens"]) for c in categorias().values()), erros=m["erros"])

    @app.route("/c/<cat>")
    def categoria(cat: str):
        info = categorias().get(cat)
        if not info:
            if cat not in manifest()["categorias"]:
                abort(404)
            info = {**manifest()["categorias"][cat], "itens": []}  # a outra versão tem, esta não
        q = request.args.get("q", "").strip()
        if cat == "funcoes":
            return funcoes(info, q)
        itens = [i for i in info["itens"]
                 if q.lower() in i["nome"].lower() or q.lower() in i["origem"].lower()]
        total_pag = max(1, -(-len(itens) // POR_PAGINA))
        pagina = min(max(1, request.args.get("page", 1, type=int)), total_pag)
        inicio = (pagina - 1) * POR_PAGINA
        return render_template_string(CAT, cat=cat, info=info, q=q, achados=len(itens),
                                      itens=itens[inicio:inicio + POR_PAGINA],
                                      pagina=pagina, total_pag=total_pag)

    def funcoes(info: dict, q: str):
        classes, b = [], q.lower()
        for i in info["itens"]:
            f = raiz / i["rel"]
            k = i["rel"], f.stat().st_mtime_ns
            if k not in lidas:
                lidas[k] = json.loads(f.read_text(encoding="utf-8"))
            for c in lidas[k]:
                if b and b not in c["classe"].lower():
                    achadas = [x for x in c["funcoes"] if b in x.lower()]
                    if not achadas:
                        continue
                    c = {**c, "funcoes": achadas, "variaveis": []}
                classes.append({**c, "fonte": i["nome"].rsplit(".", 1)[0]})
        total_pag = max(1, -(-len(classes) // POR_PAGINA))
        pagina = min(max(1, request.args.get("page", 1, type=int)), total_pag)
        return render_template_string(FUNCOES, cat="funcoes", info=info, q=q, total=len(classes),
                                      achadas=sum(len(c["funcoes"]) for c in classes), pagina=pagina,
                                      classes=classes[(pagina - 1) * POR_PAGINA:pagina * POR_PAGINA], total_pag=total_pag)

    def movimentos(it: dict) -> list[dict]:
        """Animações separadas (Unreal) que servem neste modelo ou personagem."""
        rels, pasta = {it["rel"]}, None
        if it["tipo"] == "personagem":
            d = json.loads((raiz / it["rel"]).read_text(encoding="utf-8"))
            rels, pasta = {p["rel"] for p in d["pecas"]}, d["pasta"].rstrip("/") + "/"
        return [i for i in manifest()["categorias"].get("animacoes", {}).get("itens", [])
                if i.get("modelo") in rels or pasta and i.get("modelo") and i["origem"].startswith(pasta)]

    @app.route("/movimentos/<path:rel>")
    def api_movimentos(rel: str):
        manifest()
        if not (it := cache["por_rel"].get(rel)) or preview_de(it) != "3d":
            abort(404)
        return jsonify([{"nome": i["nome"].rsplit(".", 1)[0], "rel": i["rel"]} for i in movimentos(it)])

    @app.route("/f/<path:rel>")
    def arquivo(rel: str):
        manifest()
        tipo = cache["tipos"].get(rel)
        if tipo is None:  # só serve o que está no manifesto
            abort(404)
        mime = MIME.get(tipo)
        if not (raiz / rel).is_file():
            abort(404)
        r = send_file(raiz / rel, mimetype=mime or "application/octet-stream",
                                as_attachment=mime is None, conditional=True)
        r.headers["X-Content-Type-Options"] = "nosniff"
        return r

    @app.route("/3d/<path:rel>")
    def modelo(rel: str):
        manifest()
        it = cache["por_rel"].get(rel)
        if not it or preview_de(it) != "3d":
            abort(404)
        return render_template_string(VISOR, it=it, cat=it["categoria"])

    @app.route("/visor3d.js")
    def visor_js():
        return app.response_class(VISOR_JS, mimetype="text/javascript", headers={"Cache-Control": "no-store"})

    @app.route("/three/<path:nome>")
    def three(nome: str):
        return send_from_directory(THREE, nome, mimetype="text/javascript", max_age=86400)

    @app.route("/api/manifest")
    def api_manifest():
        return jsonify(manifest())

    return app


# ---------------------------------------------------------------- templates

ESTILO = """
    :root { --bg:#12171b; --nav:#1a2026; --card:#232b32; --fg:#eef1f3; --dim:#94a1ac; --accent:#eba54a; --linha:#36424c; }
    * { box-sizing: border-box; }
    body { font-family: system-ui, sans-serif; margin: 0; background: var(--bg); color: var(--fg);
           display: grid; grid-template-columns: 215px 1fr; min-height: 100vh; }
    nav { background: var(--nav); border-right: 1px solid var(--linha); padding: 18px 10px; }
    nav > * { margin-left: 8px; } nav h2 { font-size: 17px; margin: 10px 8px 2px; overflow-wrap: anywhere; }
    nav .dim { margin-bottom: 16px; }
    .aba { display: flex; justify-content: space-between; margin: 2px 0; padding: 10px; border-radius: 6px; color: var(--dim); }
    .aba:hover { color: var(--fg); } .aba.ativa { background: var(--card); color: var(--accent); font-weight: 600; }
    main { padding: 20px 24px; min-width: 0; }
    @media (max-width: 700px) { body { display: block; } }
    a { color: var(--accent); text-decoration: none; }
    h1 { margin: 6px 0 12px; font-size: 24px; }
    .dim { color: var(--dim); font-size: 13px; }
    .versoes { display: flex; gap: 4px; border-bottom: 1px solid var(--linha); margin-bottom: 16px; }
    .versoes a { padding: 10px 18px; color: var(--dim); border-bottom: 2px solid transparent; margin-bottom: -1px; }
    .versoes a:hover { color: var(--fg); }
    .versoes a.ativa { color: var(--accent); border-color: var(--accent); font-weight: 600; }
    .grid { display: grid; gap: 14px; grid-template-columns: repeat(auto-fill, minmax(220px, 1fr)); margin-top: 20px; }
"""

NAV = """
  <nav>
    {% if request.script_root %}<a class="volta" href="/">← Biblioteca</a>{% endif %}
    <h2>{{ titulo }}</h2><div class="dim">raio-X do jogo</div>
    <a href="{{ ir('home') }}" class="aba {{ 'ativa' if not cat }}">Visão geral</a>
    {% for c in menu %}<a class="aba {{ 'ativa' if c.id == cat }}" href="{{ ir('categoria', cat=c.id) }}">{{ c.label }}
      <span>{{ c.total }}</span></a>{% endfor %}
  </nav>
"""

VERSOES = """
  {% if v %}<div class="versoes" role="navigation" aria-label="Versão do jogo">
    {% for id, nome in (('desktop', 'Desktop'), ('vr', 'VR')) %}
    <a class="{{ 'ativa' if v == id }}" {% if v == id %}aria-current="page"{% endif %}
       href="{{ url_for(request.endpoint, v=id, **(request.view_args or {})) }}{% if q %}&q={{ q|urlencode }}{% endif %}">{{ nome }}</a>{% endfor %}
  </div>{% endif %}
"""

ABAS = """
  {% if abas3d and cat in ('cenarios', 'personagens', 'modelos', 'animacoes') %}<div class="versoes" role="navigation" aria-label="Conteúdo 3D">
    {% for id, nome, n in abas3d %}
    <a class="{{ 'ativa' if cat == id }}" {% if cat == id %}aria-current="page"{% endif %} href="{{ ir('categoria', cat=id) }}">{{ nome }} <span class="dim">{{ n }}</span></a>{% endfor %}
  </div>{% endif %}
"""

MAPA = """<script type="importmap">{"imports": {"three": "{{ url_for('three', nome='three.module.js') }}"}}</script>"""

HOME = """<!DOCTYPE html>
<html lang="pt-BR">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{{ titulo }}</title>
  <style>""" + ESTILO + """
    .card { background: var(--card); border-radius: 12px; padding: 20px; color: inherit;
            border: 1px solid transparent; transition: border .15s; }
    .card:hover { border-color: var(--accent); }
    .icon { font-size: 32px; }
    .count { font-size: 26px; font-weight: bold; color: var(--accent); }
    .thumbs { display: flex; gap: 4px; margin-top: 8px; }
    .thumbs img { width: 34px; height: 34px; object-fit: cover; border-radius: 4px; background: #000; }
    details { margin-top: 24px; } li { margin: 4px 0; overflow-wrap: anywhere; }
  </style>
</head>
<body>
""" + NAV + """  <main>""" + VERSOES + """
  <h1>Visão geral</h1>
  <div class="dim">{{ total }} arquivos extraídos</div>
  <div class="grid">
    {% for c in categorias %}
    <a class="card" href="{{ ir('categoria', cat=c.id) }}">
      <div class="icon">{{ c.icon }}</div>
      <strong>{{ c.label }}</strong>
      <div><span class="count">{{ c.total }}</span> <span class="dim">{{ 'funções' if c.id == 'funcoes' else 'arquivos' }}</span></div>
      <div class="thumbs">
        {% for i in c.amostra %}<img loading="lazy" alt="" src="{{ url_for('arquivo', rel=i.rel) }}">{% endfor %}
      </div>
    </a>
    {% else %}<p>Nenhum recurso encontrado.</p>{% endfor %}
  </div>
  {% if erros %}
  <details><summary>⚠️ {{ erros|length }} erros</summary>
    <ul class="dim">{% for e in erros[:200] %}<li><b>{{ e.origem }}</b>: {{ e.erro }}</li>{% endfor %}</ul>
  </details>
  {% endif %}
  </main>
</body>
</html>
"""

CAT = """<!DOCTYPE html>
<html lang="pt-BR">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{{ info.label }}</title>
  <style>""" + ESTILO + """
    .search { width: 320px; max-width: 100%; padding: 10px 14px; border-radius: 8px;
              border: 1px solid var(--linha); background: #0d1117; color: var(--fg); }
    .item { background: var(--card); border-radius: 10px; overflow: hidden; }
    .item img, .item video { width: 100%; height: 180px; object-fit: contain; display: block;
      background: repeating-conic-gradient(#3a444d 0 25%, #2c353d 0 50%) 0 0 / 20px 20px; }
    .item audio { width: 100%; display: block; }
    .placeholder { height: 180px; display: flex; align-items: center; justify-content: center; font-size: 48px; }
    .audio .placeholder { height: 126px; }
    .meta { padding: 10px 12px; }
    .meta > * { display: block; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; margin-top: 3px; }
    .pager { margin: 20px 0; display: flex; gap: 12px; align-items: center; }
  </style>
</head>
<body>
""" + NAV + """  <main>""" + VERSOES + ABAS + """
  <h1>{{ info.icon }} {{ info.label }} <span class="dim">({{ achados }} arquivos)</span></h1>
  <form>{% if v %}<input type="hidden" name="v" value="{{ v }}">{% endif %}<input class="search" type="search" name="q" value="{{ q }}" aria-label="Filtrar"
               placeholder="Filtrar por nome ou origem (Enter)"></form>
  <div class="grid">
    {% for it in itens %}
    {% set url = url_for('arquivo', rel=it.rel) %}{% set p = it|preview %}
    {% set abre = ir('modelo', rel=it.rel) if p == '3d' else url %}
    <div class="item {{ p }}">
      {% if p == 'image' %}<a href="{{ url }}" target="_blank"><img loading="lazy" src="{{ url }}" alt="{{ it.nome }}"></a>
      {% elif p == 'audio' %}<div class="placeholder">🔊</div><audio controls preload="none" src="{{ url }}"></audio>
      {% elif p == 'video' %}<video controls preload="metadata" src="{{ url }}"></video>
      {% elif p == '3d' %}<a class="placeholder mini" href="{{ abre }}" data-url="{{ url }}" data-tipo="{{ it.tipo }}"
        data-tamanho="{{ it.tamanho }}" data-cat="{{ cat }}" {% if it.modelo %}data-modelo="{{ url_for('arquivo', rel=it.modelo) }}"{% endif %}>{{ info.icon }}</a>
      {% else %}<a class="placeholder" href="{{ url }}" target="_blank">{{ info.icon }}</a>{% endif %}
      <div class="meta">
        <a href="{{ abre }}" {% if p != '3d' %}target="_blank"{% endif %} title="{{ it.nome }}">{{ it.nome }}</a>
        <span class="dim">{{ it.tipo }} · {{ it.tamanho|tamanho }}{% if it.animacoes %} · {{ it.animacoes }} animações{% endif %}{% if it.quadros %} · {{ it.quadros }} quadros{% endif %}{% if it.pecas %} · {{ it.pecas }} peças{% endif %}</span>
        <span class="dim" title="{{ it.origem }}">📦 {{ it.origem }}</span>
      </div>
    </div>
    {% else %}<p>Nada encontrado.</p>{% endfor %}
  </div>
  {% if total_pag > 1 %}
  <div class="pager">
    {% if pagina > 1 %}<a href="{{ ir('categoria', cat=cat, q=q, page=pagina - 1) }}">← anterior</a>{% endif %}
    <span>página {{ pagina }} / {{ total_pag }}</span>
    {% if pagina < total_pag %}<a href="{{ ir('categoria', cat=cat, q=q, page=pagina + 1) }}">próxima →</a>{% endif %}
  </div>
  {% endif %}
  </main>
  """ + MAPA + """
  <script type="module">
    if (document.querySelector('.mini')) (await import("{{ url_for('visor_js') }}")).miniaturas('.mini');
  </script>
</body>
</html>
"""

FUNCOES = """<!DOCTYPE html>
<html lang="pt-BR">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{{ info.label }}</title>
  <style>""" + ESTILO + """
    .search { width: 320px; max-width: 100%; padding: 10px 14px; border-radius: 8px;
              border: 1px solid var(--linha); background: #0d1117; color: var(--fg); }
    details { background: var(--card); border-radius: 8px; margin: 8px 0; padding: 10px 14px; }
    summary { cursor: pointer; overflow-wrap: anywhere; }
    code { display: block; padding: 3px 0 3px 16px; font: 13px ui-monospace, Consolas, monospace; overflow-wrap: anywhere; }
    h3 { font-size: 13px; color: var(--dim); margin: 12px 0 4px; } .pager { margin: 20px 0; display: flex; gap: 12px; }
  </style>
</head>
<body>""" + NAV + """
  <main>""" + VERSOES + """
  <h1>{{ info.icon }} {{ info.label }} <span class="dim">({{ achadas }} funções em {{ total }} classes)</span></h1>
  <form>{% if v %}<input type="hidden" name="v" value="{{ v }}">{% endif %}<input class="search" type="search" name="q" value="{{ q }}" aria-label="Filtrar"
        placeholder="Buscar classe ou função (Enter)"></form>
  {% for c in classes %}
  <details {{ 'open' if q and loop.index <= 20 }}><summary><b>{{ c.classe }}</b>{% if c.base %} <span class="dim">: {{ c.base }}</span>{% endif %}
    <span class="dim"> · {{ c.funcoes|length }} funções · {{ c.pasta or c.fonte }}</span></summary>
    {% for f in c.funcoes %}<code>{{ f }}</code>{% endfor %}
    {% if c.variaveis %}<h3>Variáveis</h3>{% for x in c.variaveis %}<code>{{ x }}</code>{% endfor %}{% endif %}
  </details>
  {% else %}<p>Nada encontrado.</p>{% endfor %}
  {% if total_pag > 1 %}<div class="pager">
    {% if pagina > 1 %}<a href="{{ ir('categoria', cat=cat, q=q, page=pagina - 1) }}">← anterior</a>{% endif %}
    <span>página {{ pagina }} / {{ total_pag }}</span>
    {% if pagina < total_pag %}<a href="{{ ir('categoria', cat=cat, q=q, page=pagina + 1) }}">próxima →</a>{% endif %}
  </div>{% endif %}
  </main>
</body>
</html>
"""

VISOR = """<!DOCTYPE html>
<html lang="pt-BR">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{{ it.nome }}</title>
  <style>""" + ESTILO + """
    main { display: flex; flex-direction: column; height: 100vh; }
    h1, main > .dim { overflow-wrap: anywhere; }
    .area { display: grid; grid-template-columns: 1fr 260px; gap: 16px; flex: 1; min-height: 0; margin-top: 12px; }
    #palco { background: var(--card); border-radius: 10px; overflow: hidden; min-height: 300px; min-width: 0;
             display: flex; align-items: center; justify-content: center; }
    aside { overflow-y: auto; } aside label, aside .botao { display: block; margin: 8px 0; }
    button { font: inherit; color: var(--fg); background: var(--card); border: 1px solid var(--linha);
             border-radius: 6px; padding: 7px 10px; cursor: pointer; }
    button:hover { border-color: var(--accent); } button.ativa { color: var(--accent); border-color: var(--accent); }
    #clipes button, #clipes a { display: block; width: 100%; text-align: left; margin: 4px 0; overflow-wrap: anywhere; }
    .busca { width: 100%; padding: 8px 10px; border-radius: 6px; border: 1px solid var(--linha); background: #0d1117; color: var(--fg); }
    #pecas details { margin: 6px 0; } #pecas summary { cursor: pointer; } #pecas label { margin: 5px 0 5px 14px; overflow-wrap: anywhere; }
    #controles input[type=range] { width: 100%; }
    .area.com-mapa { grid-template-columns: 1fr minmax(300px, 1fr) 220px; }
    #mapa { display: flex; flex-direction: column; gap: 8px; min-height: 0; min-width: 0; overflow-y: auto; }
    #mapa[hidden] { display: none; } #mapa h2 { font-size: 16px; margin: 0; overflow-wrap: anywhere; }
    #mapa-quadro { width: 100%; max-width: 60vh; aspect-ratio: 1; border-radius: 8px;
                   background: repeating-conic-gradient(#39424a 0 25%, #252d33 0 50%) 0 0 / 24px 24px; }
    .linha { display: flex; flex-wrap: wrap; gap: 8px 14px; align-items: center; } .linha label { margin: 0; }
    #mapa-lista { display: grid; grid-template-columns: repeat(auto-fill, minmax(84px, 1fr)); gap: 8px; }
    #mapa-lista button { font-size: 12px; padding: 6px; overflow-wrap: anywhere; display: flex; flex-direction: column; align-items: center; gap: 4px; }
    #mapa-lista canvas { width: 64px; height: 64px; border-radius: 4px; background: #39424a; }
    @media (max-width: 900px) { .area, .area.com-mapa { grid-template-columns: 1fr; grid-template-rows: 60vh auto; } main { height: auto; } }
  </style>
</head>
<body>""" + NAV + """
  <main>
  <a href="{{ ir('categoria', cat=cat) }}">← Voltar</a>
  <h1>{{ it.nome }}</h1>
  <div class="dim"><span id="dados">carregando…</span> · {{ it.tamanho|tamanho }} · 📦 {{ it.origem }}</div>
  <div class="area">
    <div id="palco"><span class="dim">carregando…</span></div>
    <section id="mapa" aria-label="Mapa de textura" hidden>
      <h2 id="mapa-nome"></h2>
      <div class="dim" id="mapa-dados"></div>
      <div class="linha" id="mapa-tipos"></div>
      <canvas id="mapa-quadro"></canvas>
      <div class="linha"><label><input type="checkbox" id="mapa-uv" checked> Recorte das peças</label>
        <label><input type="checkbox" id="mapa-destaque" checked> Destacar no 3D</label>
        <button id="mapa-baixar">Baixar PNG</button></div>
      <div class="dim">Clique numa textura ou numa parte do modelo.</div>
      <div id="mapa-lista"></div>
    </section>
    <aside>
      <button id="mapa-abrir" aria-expanded="false" aria-controls="mapa" hidden>Mapa de textura</button>
      {% if it.tipo != 'personagem' %}<a class="botao" href="{{ url_for('arquivo', rel=it.rel) }}" download="{{ it.nome }}">Baixar .{{ it.tipo }}</a>{% endif %}
      {% if it.modelo %}<a class="botao" href="{{ ir('modelo', rel=it.modelo) }}">Abrir o modelo</a>{% endif %}
      <label><input type="checkbox" id="grade" {{ "checked" if cat != "cenarios" }}> Grade</label>
      <label><input type="checkbox" id="ossos"> Esqueleto</label>
      <label><input type="checkbox" id="arame"> Aramado</label>
      <div id="controles" hidden>
        <button id="pausa">Pausar</button>
        <select id="vel" aria-label="Velocidade"><option value="0.25">0,25×</option><option value="0.5">0,5×</option>
          <option value="1" selected>1×</option><option value="2">2×</option></select>
        <input type="range" id="tempo" min="0" step="0.01" value="0" aria-label="Tempo">
      </div>
      <div id="pecas"></div>
      <div id="andar" hidden><button id="entrar">Andar pelo cenário</button>
        <p class="dim">Arraste para olhar. Ande com W A S D, suba e desça com E e Q; Shift acelera.</p></div>
      <input id="busca" class="busca" type="search" placeholder="Filtrar animações" aria-label="Filtrar animações" hidden>
      <div id="clipes"></div>
    </aside>
  </div>
  </main>
  """ + MAPA + """
  <script type="module">
    const palco = document.getElementById('palco');
    try {
      const { abrir } = await import("{{ url_for('visor_js') }}");
      await abrir(palco, { url: {{ url_for('arquivo', rel=it.rel)|tojson }}, tipo: {{ it.tipo|tojson }},
                           modelo: {{ (url_for('arquivo', rel=it.modelo) if it.modelo else none)|tojson }},
                           cat: {{ cat|tojson }}, movimentos: {{ url_for('api_movimentos', rel=it.rel)|tojson }} });
    } catch (e) { palco.textContent = /404/.test(e.message)
      ? 'Este arquivo está sendo refeito agora ou foi substituído. Volte à lista e tente de novo quando a extração terminar.'
      : 'Não foi possível abrir: ' + e.message; }
  </script>
</body>
</html>
"""


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    ap.add_argument("--recursos", default="./recursos", type=Path)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", default=5000, type=int)
    ap.add_argument("--debug", action="store_true")
    args = ap.parse_args()

    if not (args.recursos / "manifest.json").exists():
        raise SystemExit(f"manifest.json não encontrado em {args.recursos}. Rode o extrator primeiro.")

    print(f"→ http://{args.host}:{args.port}")
    build_app(args.recursos).run(host=args.host, port=args.port, debug=args.debug)


if __name__ == "__main__":
    main()
