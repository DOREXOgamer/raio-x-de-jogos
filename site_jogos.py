#!/usr/bin/env python3
"""
site_jogos.py — site local: busca os jogos do PC, extrai os recursos e abre a galeria.

Uso:
    python site_jogos.py                     # http://127.0.0.1:5000
    python site_jogos.py --dados D:/extraidos  # onde guardar as extrações
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path

from flask import Flask, jsonify, request

import buscador
import extrator
import godot
import unreal_pak
import viewer

ESCOLHER = """
import sys, tkinter
from tkinter import filedialog
r = tkinter.Tk(); r.withdraw(); r.attributes("-topmost", True)
f = filedialog.askdirectory if sys.argv[1] == "pasta" else filedialog.askopenfilename
sys.stdout.buffer.write((f(parent=r, title="Escolha o jogo") or "").encode("utf-8"))
"""


# engines com pacotes que podem ser criptografados -> módulo que acha a chave
COM_CHAVE = {"Unreal": unreal_pak, "Godot": godot}


class Biblioteca:
    """Jogos conhecidos + fila de extração (um jogo por vez)."""

    def __init__(self, dados: Path):
        self.dados = dados.resolve()
        self.dados.mkdir(parents=True, exist_ok=True)
        self.arquivo = self.dados / "biblioteca.json"
        self.lock = threading.RLock()
        self.fila: queue.Queue[str] = queue.Queue()
        self.cancelar: set[str] = set()
        self.buscando = False
        self.jogos: dict[str, dict] = {}
        if self.arquivo.exists():
            self.jogos = json.loads(self.arquivo.read_text("utf-8"))
        for j in self.jogos.values():  # o site foi fechado no meio de uma extração
            if j["status"] in ("fila", "extraindo"):
                j.update(status="interrompido", mensagem="O site foi fechado durante a extração")
            if j.get("cripto", {}).get("estado") == "procurando":
                del j["cripto"]
        threading.Thread(target=self._trabalhar, daemon=True).start()

    def salvar(self) -> None:
        with self.lock:
            tmp = self.arquivo.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.jogos, indent=2, ensure_ascii=False), "utf-8")
            os.replace(tmp, self.arquivo)

    def pasta(self, jid: str) -> Path:
        return self.dados / jid

    def incluir(self, info: dict) -> str:
        jid = hashlib.sha1(os.path.normcase(info["caminho"]).encode()).hexdigest()[:12]
        with self.lock:
            novo = {"status": "novo", "mensagem": "", "feito": 0, "total": 0, "arquivos": 0}
            self.jogos[jid] = {**novo, **self.jogos.get(jid, {}), **info}
        return jid

    def buscar(self) -> None:
        with self.lock:
            if self.buscando:
                return
            self.buscando = True

        def rodar():
            try:
                achados = {self.incluir(i) for i in buscador.buscar()}
                with self.lock:  # some com jogos desinstalados que nunca foram extraídos
                    for jid, j in list(self.jogos.items()):
                        if jid not in achados and j["status"] == "novo" and not Path(j["caminho"]).exists():
                            del self.jogos[jid]
                self.salvar()
            finally:
                self.buscando = False
        threading.Thread(target=rodar, daemon=True).start()

    def chaves(self, jid: str) -> list[bytes]:
        return [bytes.fromhex(c) for c in self.jogos[jid].get("chaves", [])]

    def procurar_chaves(self, jid: str) -> None:
        """Acha a chave de cada .pak criptografado que as chaves já conhecidas não abrem."""
        j = self.jogos[jid]
        raiz = Path(j["caminho"])

        def aviso(msg):
            j["cripto"] = {"estado": "procurando", "msg": msg}
        try:
            aviso("Lendo os pacotes")
            _, faltam = COM_CHAVE[j["engine"]].situacao(raiz, self.chaves(jid))
            for pak in list(faltam):
                if pak not in faltam:
                    continue  # uma chave achada antes já abre este
                if chave := COM_CHAVE[j["engine"]].procurar_chave(raiz, pak, aviso):
                    j.setdefault("chaves", []).append(chave.hex())
                    faltam = COM_CHAVE[j["engine"]].situacao(raiz, self.chaves(jid))[1]
            self.resumir_chaves(jid)
        except Exception as e:
            j["cripto"] = {"estado": "erro", "msg": f"Busca falhou: {e}"}
        self.salvar()

    def resumir_chaves(self, jid: str) -> None:
        j = self.jogos[jid]
        total, faltam = COM_CHAVE[j["engine"]].situacao(Path(j["caminho"]), self.chaves(jid))
        if faltam:
            j["cripto"] = {"estado": "faltando", "msg": "Chave não encontrada para: " + ", ".join(p.name for p in faltam)}
        elif j.get("chaves"):
            j["cripto"] = {"estado": "ok", "msg": "Chave encontrada e validada"}
        elif total:
            j["cripto"] = {"estado": "ok", "msg": "Não precisa de chave: os pacotes não são criptografados"}
        else:
            j["cripto"] = {"estado": "ok", "msg": "Nenhum pacote encontrado"}

    def enfileirar(self, jid: str, so_3d: bool = False) -> None:
        with self.lock:
            j = self.jogos[jid]
            if j["status"] in ("fila", "extraindo"):
                return
            self.cancelar.discard(jid)
            j.update(status="fila", mensagem="", feito=0, total=0, so_3d=so_3d)
        self.fila.put(jid)

    def _trabalhar(self) -> None:
        while True:
            jid = self.fila.get()
            with self.lock:
                j = self.jogos.get(jid)
                if j is None or j["status"] != "fila":
                    continue
                j["status"] = "extraindo"

            def progresso(i, n, nome):
                j.update(feito=i, total=n, mensagem=nome)

            try:
                if j["engine"] in COM_CHAVE:
                    self.procurar_chaves(jid)
                comum = dict(progresso=progresso, chaves=self.chaves(jid),
                             detalhe=lambda msg: j.update(mensagem=msg), cancelado=lambda: jid in self.cancelar)
                if j.get("so_3d"):
                    ext, motivo = extrator.adicionar_3d(Path(j["caminho"]), self.pasta(jid), **comum)
                else:
                    ext, motivo = extrator.executar(Path(j["caminho"]), self.pasta(jid), usar_carve=True,
                                                    limpar=True, copiar_desconhecidos=False, **comum)
                j["tem_3d"] = "" if motivo else "cenas"
                j.update(status="parcial" if motivo else "pronto", arquivos=len(ext.registros),
                         feito=j["total"], mensagem=f"Interrompido: {motivo}" if motivo else
                         (f"{len(ext.erros)} avisos" if ext.erros else ""))
            except Exception as e:
                j.update(status="erro", mensagem=str(e))
            self.salvar()


def build_site(bib: Biblioteca) -> Flask:
    app = Flask(__name__)
    galerias: dict[str, tuple[str, Flask]] = {}

    @app.get("/")
    def home():
        return PAGINA

    @app.get("/api/estado")
    def estado():
        with bib.lock:
            jogos = [{**j, "id": k, "suporte": buscador.SUPORTE[j["engine"]],
                      "galeria": (bib.pasta(k) / "manifest.json").exists() and (j["status"] != "extraindo" or j.get("so_3d", False))}
                     for k, j in bib.jogos.items()]
        return jsonify(jogos=jogos, buscando=bib.buscando, dados=str(bib.dados),
                       livre=shutil.disk_usage(bib.dados).free)

    @app.post("/api/buscar")
    def buscar():
        bib.buscar()
        return jsonify(ok=True)

    @app.post("/api/escolher")
    def escolher():
        modo = "arquivo" if request.get_json().get("modo") == "arquivo" else "pasta"
        p = subprocess.run([sys.executable, "-c", ESCOLHER, modo], capture_output=True, timeout=600)
        return jsonify(caminho=p.stdout.decode("utf-8", "replace"))

    @app.post("/api/adicionar")
    def adicionar():
        texto = str(request.get_json().get("caminho", "")).strip().strip('"')
        caminho = Path(texto)
        if not texto or not caminho.is_absolute() or not caminho.exists():
            return jsonify(erro="Caminho não encontrado. Use o caminho completo, como D:\\Jogos\\MeuJogo."), 400
        caminho = caminho.resolve()
        if caminho == Path(caminho.anchor):
            return jsonify(erro="Escolha a pasta do jogo, não o disco inteiro."), 400
        if bib.dados.is_relative_to(caminho) or caminho.is_relative_to(bib.dados):
            return jsonify(erro="Essa pasta contém (ou é) a pasta das extrações."), 400
        jid = bib.incluir(buscador.descrever(caminho))
        bib.salvar()
        return jsonify(id=jid)

    @app.post("/api/jogo/<jid>/<acao>")
    def jogo(jid: str, acao: str):
        with bib.lock:
            j = bib.jogos.get(jid)
            if j is None:
                return jsonify(erro="Jogo não encontrado."), 404
            if acao == "extrair":
                bib.enfileirar(jid)
            elif acao == "adicionar-3d":
                if j["engine"] not in ("Unity", "Unreal") or not (bib.pasta(jid) / "manifest.json").exists():
                    return jsonify(erro="Extraia o jogo primeiro (só Unity e Unreal)."), 400
                bib.enfileirar(jid, so_3d=True)
            elif acao == "cancelar":
                bib.cancelar.add(jid)
                if j["status"] == "fila":
                    j.update(status="novo", mensagem="")
            elif acao in ("procurar-chave", "chave") and j["engine"] not in COM_CHAVE:
                return jsonify(erro="A busca de chave só existe para Unreal e Godot."), 400
            elif acao == "procurar-chave":
                if j["status"] in ("fila", "extraindo") or j.get("cripto", {}).get("estado") == "procurando":
                    return jsonify(erro="Este jogo já está sendo processado."), 409
                j["cripto"] = {"estado": "procurando", "msg": "Começando"}
                threading.Thread(target=bib.procurar_chaves, args=(jid,), daemon=True).start()
            elif acao == "chave":
                try:
                    chave = unreal_pak.ler_chave(str(request.get_json().get("chave", "")))
                except ValueError as e:
                    return jsonify(erro=str(e)), 400
                raiz, antes = Path(j["caminho"]), bib.chaves(jid)
                if len(COM_CHAVE[j["engine"]].situacao(raiz, antes + [chave])[1]) == len(COM_CHAVE[j["engine"]].situacao(raiz, antes)[1]):
                    return jsonify(erro="Essa chave não abre nenhum pacote pendente deste jogo."), 400
                j.setdefault("chaves", []).append(chave.hex())
                bib.resumir_chaves(jid)
                bib.salvar()
            elif acao == "remover":  # tira da lista; não apaga nada do disco
                if j["status"] in ("fila", "extraindo"):
                    return jsonify(erro="Cancele a extração primeiro."), 409
                del bib.jogos[jid]
                bib.salvar()
            else:
                return jsonify(erro="Ação inválida."), 404
        return jsonify(ok=True)

    flask_wsgi = app.wsgi_app

    def wsgi(env, start):
        def negar(status, msg):
            start(status, [("Content-Type", "text/plain; charset=utf-8")])
            return [msg.encode()]

        # Só aceita chamadas da própria página: outro site aberto no navegador não
        # pode mandar extrair pastas (CSRF) nem ler a galeria (DNS rebinding).
        host = env.get("HTTP_HOST", "").rsplit(":", 1)[0]
        if host not in ("127.0.0.1", "localhost"):
            return negar("403 Forbidden", "host não permitido")
        if env["REQUEST_METHOD"] == "POST" and env.get("HTTP_X_SITE_JOGOS") != "1":
            return negar("403 Forbidden", "origem não permitida")

        partes = env.get("PATH_INFO", "").split("/", 3)  # /jogo/<id>/<resto>
        if len(partes) == 4 and partes[1] == "jogo":
            jid = partes[2]
            j = bib.jogos.get(jid)
            if j is None or not (bib.pasta(jid) / "manifest.json").exists():
                return negar("404 Not Found", "Este jogo ainda não foi extraído.")
            if jid not in galerias or galerias[jid][0] != j["nome"]:
                galerias[jid] = (j["nome"], viewer.build_app(bib.pasta(jid), j["nome"]))
            env["SCRIPT_NAME"] = f"/jogo/{jid}"
            env["PATH_INFO"] = "/" + partes[3]
            return galerias[jid][1].wsgi_app(env, start)
        return flask_wsgi(env, start)

    app.wsgi_app = wsgi
    return app


PAGINA = r"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Raio-X de jogos</title>
<style>
  :root { --bg:#12171b; --nav:#1a2026; --card:#232b32; --fg:#eef1f3; --dim:#94a1ac; --accent:#eba54a; --linha:#36424c;
          --ok:#7cc08a; --erro:#ec7f72; }
  * { box-sizing: border-box; }
  body { margin: 0; font: 15px system-ui, sans-serif; background: var(--bg); color: var(--fg);
         display: grid; grid-template-columns: 215px 320px 1fr; height: 100vh; }
  nav, aside { background: var(--nav); border-right: 1px solid var(--linha); padding: 18px 16px; overflow: auto; }
  nav { padding: 18px 10px; } nav h1 { font-size: 17px; margin: 0 8px 2px; } nav p { margin: 0 8px 18px; }
  h2 { font-size: 18px; margin: 0 0 16px; }
  .dim, label { color: var(--dim); font-size: 13px; }
  label { display: block; margin: 18px 0 6px; }
  .aba { display: flex; justify-content: space-between; width: 100%; border: 0; background: none; color: var(--dim);
         text-align: left; padding: 10px; margin: 2px 0; }
  .aba.ativa { background: var(--card); color: var(--accent); font-weight: 600; }
  button, .botao, input { font: inherit; color: var(--fg); background: var(--card); border: 1px solid var(--linha);
         border-radius: 5px; padding: 8px 12px; }
  button, .botao { cursor: pointer; text-decoration: none; display: inline-block; }
  button:hover, .botao:hover { border-color: var(--accent); } button:disabled { opacity: .5; cursor: default; }
  :focus-visible { outline: 2px solid var(--accent); outline-offset: 1px; }
  .principal { background: var(--accent); border-color: var(--accent); color: #1b1408; font-weight: 600; }
  aside input, .cheio { width: 100%; } .linha { display: flex; gap: 6px; margin-top: 6px; } .linha > * { flex: 1; }
  #aviso { color: var(--erro); min-height: 20px; margin-top: 8px; font-size: 13px; }
  main { overflow: auto; padding: 18px 22px; }
  .jogo { background: var(--card); border: 1px solid var(--linha); border-radius: 6px; padding: 12px 14px; margin-bottom: 8px;
          display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 4px 16px; align-items: center; }
  .jogo b { overflow-wrap: anywhere; } .caminho { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .acoes { grid-row: 1 / span 3; grid-column: 2; display: flex; gap: 6px; }
  .chave { grid-column: 1 / -1; display: flex; flex-wrap: wrap; gap: 6px 10px; align-items: center; }
  .chave:empty { display: none; } .chave button { padding: 3px 9px; font-size: 13px; } .alerta { color: var(--accent); }
  code { font-size: 12px; overflow-wrap: anywhere; user-select: all; color: var(--fg); }
  .engine { font-size: 12px; margin-left: 8px; color: var(--dim); } .bom { color: var(--ok); }
  .erro { color: var(--erro); } progress { width: 100%; height: 6px; accent-color: var(--accent); }
  @media (max-width: 950px) { body { display: block; height: auto; } nav, aside { border: 0; }
    .jogo { display: block; } .acoes { margin-top: 8px; } }
</style>
</head>
<body>
<nav>
  <h1>Raio-X de jogos</h1><p class="dim">biblioteca local</p>
  <div id="abas"></div>
</nav>
<aside>
  <h2>Encontrar jogos</h2>
  <button class="principal cheio" id="buscar">Buscar jogos no PC</button>
  <p class="dim">Procura na Steam, Epic, GOG e em pastas como Jogos e Games.</p>
  <form id="form">
    <label for="caminho">Ou informe o local do jogo</label>
    <input id="caminho" placeholder="D:\Jogos\MeuJogo" autocomplete="off" spellcheck="false">
    <div class="linha">
      <button type="button" data-modo="pasta">Pasta…</button>
      <button type="button" data-modo="arquivo">Arquivo…</button>
    </div>
    <div class="linha"><button>Adicionar</button></div>
  </form>
  <div id="aviso" role="alert"></div>
  <label for="filtro">Filtrar a lista</label>
  <input id="filtro" type="search" placeholder="Nome ou engine">
  <label>Extrações guardadas em</label>
  <div class="dim" id="dados" style="overflow-wrap:anywhere"></div>
</aside>
<main><h2 id="titulo"></h2><div id="lista"></div></main>
<script>
const $ = id => document.getElementById(id);
const ABAS = {
  todos: ['Todos', () => true],
  bom: ['Bem suportados', j => j.suporte[0] === 'bom'],
  parcial: ['Suporte parcial', j => j.suporte[0] !== 'bom'],
  extraidos: ['Extraídos', j => j.galeria],
};
let aba = 'todos', estado = {jogos: []}, ultimo = '', timer;

const el = (tag, props = {}, ...filhos) => {
  const e = Object.assign(document.createElement(tag), props); e.append(...filhos); return e;
};
const tam = n => n == null ? '' : n < 1e6 ? (n / 1e3).toFixed(0) + ' KB' : n < 1e9 ? (n / 1e6).toFixed(0) + ' MB' : (n / 1e9).toFixed(1) + ' GB';

async function post(url, corpo = {}) {
  $('aviso').textContent = '';
  try {
    const r = await fetch(url, {method: 'POST', body: JSON.stringify(corpo),
      headers: {'Content-Type': 'application/json', 'X-Site-Jogos': '1'}});
    const j = await r.json();
    if (!r.ok) throw Error(j.erro);
    atualizar();
    return j;
  } catch (e) { $('aviso').textContent = e.message; }
}

function cartao(j) {
  const ativo = j.status === 'fila' || j.status === 'extraindo';
  const acao = (texto, nome, classe = '') => el('button', {textContent: texto, className: classe,
    onclick: () => post(`/api/jogo/${j.id}/${nome}`)});
  const acoes = el('div', {className: 'acoes'});
  if (j.galeria) acoes.append(el('a', {className: 'botao principal', href: `/jogo/${j.id}/`, textContent: 'Abrir galeria'}));
  if (!ativo && j.galeria && j.tem_3d !== 'cenas' && ['Unity', 'Unreal'].includes(j.engine)) acoes.append(acao('Adicionar 3D e funções', 'adicionar-3d'));
  if (ativo) acoes.append(acao('Cancelar', 'cancelar'));
  else acoes.append(acao(j.status === 'novo' ? 'Extrair' : 'Extrair de novo', 'extrair', j.galeria ? '' : 'principal'),
                    acao('Remover da lista', 'remover'));
  const texto = {
    novo: j.suporte[1], fila: 'Na fila', extraindo: `${j.feito} de ${j.total} · ${j.mensagem}`,
    pronto: `${j.arquivos} recursos extraídos${j.mensagem ? ' · ' + j.mensagem : ''}`,
    parcial: `${j.arquivos} recursos · ${j.mensagem}`, interrompido: j.mensagem, erro: 'Erro: ' + j.mensagem,
  }[j.status];
  const info = el('div', {className: 'dim caminho' + (j.status === 'erro' ? ' erro' : ''), textContent: texto, title: texto});
  if (j.status === 'extraindo') info.append(el('progress', {max: j.total || 1, value: j.feito}));
  const chave = el('div', {className: 'chave dim'});
  if (['Unreal', 'Godot'].includes(j.engine)) {
    const c = j.cripto || {estado: 'nova', msg: 'Criptografia ainda não verificada'};
    chave.append(el('span', {className: c.estado === 'ok' ? 'bom' : c.estado === 'nova' ? '' : 'alerta', textContent: '🔑 ' + c.msg}));
    for (const k of j.chaves || []) chave.append(el('code', {textContent: '0x' + k.toUpperCase()}));
    if (!ativo && !['ok', 'procurando'].includes(c.estado)) chave.append(acao('Procurar chave', 'procurar-chave'));
    if (!ativo && c.estado === 'faltando') chave.append(el('button', {textContent: 'Informar chave', onclick: () => {
      const v = prompt('Chave AES (hexadecimal ou base64):');
      if (v) post(`/api/jogo/${j.id}/chave`, {chave: v});
    }}));
  }
  return el('div', {className: 'jogo'},
    el('div', {}, el('b', {textContent: j.nome}),
      el('span', {className: 'engine ' + j.suporte[0], textContent: [j.engine, j.origem, tam(j.tamanho)].filter(Boolean).join(' · ')})),
    acoes, info, el('div', {className: 'dim caminho', textContent: j.caminho, title: j.caminho}), chave);
}

function desenhar() {
  const q = $('filtro').value.toLowerCase();
  const chave = JSON.stringify([estado, aba, q]);
  if (chave === ultimo) return;  // não recria os botões (e o foco) à toa
  ultimo = chave;
  $('abas').replaceChildren(...Object.entries(ABAS).map(([id, [nome, f]]) =>
    el('button', {className: 'aba' + (id === aba ? ' ativa' : ''), onclick: () => { aba = id; desenhar(); }},
      nome, el('span', {textContent: estado.jogos.filter(f).length}))));
  $('titulo').textContent = ABAS[aba][0];
  $('buscar').disabled = estado.buscando;
  $('buscar').textContent = estado.buscando ? 'Buscando…' : 'Buscar jogos no PC';
  $('dados').textContent = `${estado.dados} (${tam(estado.livre)} livres)`;
  const jogos = estado.jogos.filter(ABAS[aba][1])
    .filter(j => (j.nome + ' ' + j.engine).toLowerCase().includes(q))
    .sort((a, b) => a.nome.localeCompare(b.nome, 'pt-BR'));
  $('lista').replaceChildren(...(jogos.length ? jogos.map(cartao)
    : [el('p', {className: 'dim', textContent: estado.jogos.length ? 'Nenhum jogo aqui.' : 'Nenhum jogo ainda. Busque no PC ou informe o local de um jogo.'})]));
}

async function atualizar() {
  clearTimeout(timer);
  try { estado = await (await fetch('/api/estado')).json(); desenhar(); }
  catch { $('aviso').textContent = 'O site foi encerrado. Abra site_jogos.py de novo.'; }
  const ativo = estado.buscando || estado.jogos.some(j => ['fila', 'extraindo'].includes(j.status) || j.cripto?.estado === 'procurando');
  timer = setTimeout(atualizar, ativo ? 1000 : 5000);
}

$('buscar').onclick = () => post('/api/buscar');
$('filtro').oninput = desenhar;
$('form').onsubmit = async e => {
  e.preventDefault();
  if (await post('/api/adicionar', {caminho: $('caminho').value})) { $('caminho').value = ''; aba = 'todos'; }
};
document.querySelectorAll('[data-modo]').forEach(b => b.onclick = async () => {
  b.disabled = true;
  const r = await post('/api/escolher', {modo: b.dataset.modo});
  b.disabled = false;
  if (r?.caminho) $('caminho').value = r.caminho;
});
atualizar();
</script>
</body>
</html>
"""


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Site local para buscar jogos e ver os recursos extraídos")
    ap.add_argument("--dados", type=Path, default=Path(__file__).parent / "dados")
    ap.add_argument("--port", type=int, default=5000)
    ap.add_argument("--sem-navegador", action="store_true")
    args = ap.parse_args()

    bib = Biblioteca(args.dados)
    if not bib.jogos:
        bib.buscar()
    url = f"http://127.0.0.1:{args.port}"
    print(f"→ {url}   (Ctrl+C encerra)")
    if not args.sem_navegador:
        threading.Timer(1, webbrowser.open, [url]).start()
    build_site(bib).run(host="127.0.0.1", port=args.port, threaded=True)


if __name__ == "__main__":
    main()
