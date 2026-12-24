#!/usr/bin/env python3
"""
economizar.py — reduz o espaço de uma extração pronta sem apagar itens da galeria.

1. Animações 3D são regravadas no formato enxuto (cada uma é conferida antes de substituir a original).
2. Arquivos idênticos (ex.: versões Desktop e VR) passam a dividir o mesmo espaço no disco (hard link).

Uso:
    python economizar.py dados/<id do jogo>       # não rode durante uma extração
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np

from glb import _REPOUSO, Glb, compactar_animacao, ler_acessor


def resumo(p: Path) -> bytes:
    with open(p, "rb") as f:
        return hashlib.file_digest(f, "sha256").digest()


class Repetidos:
    """Troca arquivos idênticos por hard links. Só calcula o resumo de quem tem o mesmo tamanho."""

    def __init__(self):
        self.vistos: dict[int, list[Path]] = {}
        self.resumos: dict[Path, bytes] = {}

    def _resumo(self, p: Path) -> bytes:
        if p not in self.resumos:
            self.resumos[p] = resumo(p)
        return self.resumos[p]

    def ver(self, p: Path) -> bool:
        tam = p.stat().st_size
        if tam < 4096:
            return False
        iguais = self.vistos.setdefault(tam, [])
        for outro in iguais:
            if outro.exists() and self._resumo(outro) == self._resumo(p):
                if os.path.samefile(outro, p):
                    return False
                tmp = p.with_name(p.name + ".link")
                try:
                    os.link(outro, tmp)
                except OSError:  # disco sem hard link ou limite de 1023 por arquivo
                    break
                os.replace(tmp, p)
                return True
        iguais.append(p)
        return False


def _curvas(dados: bytes):
    g = Glb.ler(dados)
    r = {}
    for k, a in enumerate(g.doc["animations"]):
        for c in a["channels"]:
            s = a["samplers"][c["sampler"]]
            r[k, c["target"]["node"], c["target"]["path"]] = ler_acessor(g, s["input"]), ler_acessor(g, s["output"])
    return g.doc["nodes"], r


def conferir(antes: bytes, depois: bytes) -> bool:
    """O movimento tem de ser o mesmo, dentro do arredondamento."""
    nos, a = _curvas(antes)
    nos2, d = _curvas(depois)
    if nos != nos2 or max(len(t) for t, _ in a.values()) != max(len(t) for t, _ in d.values()) and len(d) > 1 \
            and any(np.ptp(v, axis=0).max() >= 1e-5 for _, v in a.values()):
        return False
    for ch, (t, v) in a.items():
        base = np.array(nos[ch[1]].get(ch[2], _REPOUSO[ch[2]]), dtype=np.float64)[None]
        w = d[ch][1] if ch in d else base
        if len(w) not in (1, len(v)):
            return False
        e = np.abs(v - w).max(1)
        if ch[2] == "rotation":
            e = np.minimum(e, np.abs(v + w).max(1))
        if e.max() > 5e-5:
            return False
    return True


def _trabalho(p: str) -> tuple[str, int, str]:
    try:
        antes = Path(p).read_bytes()
        depois = compactar_animacao(antes)
        if len(depois) >= len(antes) * 0.97:
            return p, len(antes), "igual"
        if not conferir(antes, depois):
            return p, len(antes), "diferente"
        tmp = Path(p + ".novo")
        tmp.write_bytes(depois)
        os.replace(tmp, p)
        return p, len(depois), "ok"
    except Exception as e:
        return p, os.path.getsize(p), f"erro: {type(e).__name__}: {e}"


def economizar(pasta: Path, aviso=print) -> None:
    pasta = pasta.resolve()
    if os.name == "nt":
        pasta = Path("\\\\?\\" + str(pasta))
    m = json.loads((pasta / "manifest.json").read_text("utf-8"))
    itens = {str(pasta / r["rel"]): r for c in m["categorias"].values() for r in c["itens"]}
    rep = Repetidos()
    ligados = sum(rep.ver(Path(p)) for p in itens)  # antes, para não compactar a mesma animação duas vezes
    aviso(f"{ligados} arquivos repetidos agora dividem o mesmo espaço")
    grupos: dict = {}
    for p, r in itens.items():
        if r["categoria"] == "animacoes" and r["tipo"] == "glb":
            s = os.stat(p)
            grupos.setdefault(s.st_ino if s.st_nlink > 1 else p, []).append(p)
    contas: dict[str, int] = {}
    with ProcessPoolExecutor(4) as ex:
        por_primeiro = {g[0]: g[1:] for g in grupos.values()}
        for n, (p, tam, estado) in enumerate(ex.map(_trabalho, por_primeiro, chunksize=40), 1):
            contas[estado] = contas.get(estado, 0) + 1
            for q in [p, *por_primeiro[p]]:
                itens[q]["tamanho"] = tam
                if q != p and estado == "ok":
                    os.link(p, q + ".link")
                    os.replace(q + ".link", q)
            if n % 2000 == 0:
                aviso(f"{n} de {len(por_primeiro)} animações")
    tmp = pasta / "manifest.tmp"
    tmp.write_text(json.dumps(m, indent=2, ensure_ascii=False), "utf-8")
    os.replace(tmp, pasta / "manifest.json")
    aviso(f"animações: {contas}")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    economizar(Path(sys.argv[1]))
