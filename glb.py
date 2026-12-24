"""glb.py — leitura e escrita mínimas de glTF binário (.glb)."""
from __future__ import annotations

import io
import json
import struct

import numpy as np

_TIPOS = {1: "SCALAR", 2: "VEC2", 3: "VEC3", 4: "VEC4", 16: "MAT4"}
_COMP = {"f4": 5126, "u1": 5121, "u2": 5123, "u4": 5125}
TEXTURA_MAX = 1024
_REPOUSO = {"translation": [0, 0, 0], "rotation": [0, 0, 0, 1], "scale": [1, 1, 1]}


class Glb:
    def __init__(self, doc: dict | None = None, binario: bytes = b""):
        self.doc = doc or {"asset": {"version": "2.0", "generator": "extrator.py"}, "scene": 0,
                           "scenes": [{"nodes": []}]}
        self.bin = bytearray(binario)

    @classmethod
    def ler(cls, dados: bytes) -> "Glb":
        if dados[:4] != b"glTF":
            raise ValueError("não é um GLB")
        n = struct.unpack_from("<I", dados, 12)[0]
        doc = json.loads(dados[20:20 + n])
        return cls(doc, dados[28 + n:] if len(dados) > 28 + n else b"")

    def novo(self, lista: str, item: dict) -> int:
        itens = self.doc.setdefault(lista, [])
        itens.append(item)
        return len(itens) - 1

    def _view(self, dados: bytes, **extra) -> int:
        self.bin += b"\0" * (-len(self.bin) % 4)
        pos = len(self.bin)
        self.bin += dados
        return self.novo("bufferViews", {"buffer": 0, "byteOffset": pos, "byteLength": len(dados), **extra})

    def dados(self, a: np.ndarray, limites: bool = False, **extra) -> int:
        a = np.ascontiguousarray(a)
        largura = 1 if a.ndim == 1 else a.shape[1]
        item = {"bufferView": self._view(a.tobytes(), **extra), "componentType": _COMP[a.dtype.str[1:]],
                "count": len(a), "type": _TIPOS[largura]}
        if limites:
            b = a.reshape(len(a), largura)
            item["min"], item["max"] = b.min(0).tolist(), b.max(0).tolist()
        return self.novo("accessors", item)

    def imagem(self, img, alfa: bool) -> int:
        """Embute a imagem e devolve o índice da textura."""
        img = img.convert("RGBA" if alfa else "RGB")
        img.thumbnail((TEXTURA_MAX, TEXTURA_MAX))
        b = io.BytesIO()
        img.save(b, "PNG", compress_level=3) if alfa else img.save(b, "JPEG", quality=88)
        fonte = self.novo("images", {"bufferView": self._view(b.getvalue()),
                                     "mimeType": "image/png" if alfa else "image/jpeg"})
        return self.novo("textures", {"source": fonte})

    def animacao(self, nome: str, tempos: np.ndarray, canais: list[tuple[int, str, np.ndarray]]) -> None:
        """canais: (nó, translation|rotation|scale, valores). Curva constante vira uma chave só, curva igual
        ao repouso do nó não é gravada e rotação usa 16 bits (erro abaixo de 0,01 grau)."""
        blocos = {"<f4": bytearray(), "<i2": bytearray()}
        acessores, amostras, saidas = [], [], []

        def guardar(v, tipo, **extra):
            b = blocos[tipo]
            acessores.append(({"byteOffset": len(b), "componentType": 5126 if tipo == "<f4" else 5122, "count": len(v),
                               "type": _TIPOS[1 if v.ndim == 1 else v.shape[1]], **extra}, tipo))
            b += np.ascontiguousarray(v.astype(tipo)).tobytes()
            return len(acessores) - 1
        entradas: dict = {}
        prontos = []
        for no, alvo, v in canais:
            constante = np.ptp(v, axis=0).max() < 1e-5
            if constante:
                v = v[:1]
                base = np.array(self.doc["nodes"][no].get(alvo, _REPOUSO[alvo]))
                if min(np.abs(v - base).max(), np.abs(v + base).max() if alvo == "rotation" else 9) < 1e-5:
                    continue
            prontos.append((no, alvo, v, constante))
        for no, alvo, v, constante in prontos or [(*canais[0], False)][:len(canais)]:
            if constante not in entradas:
                t = tempos[:1 if constante else None].astype("<f4")
                entradas[constante] = guardar(t, "<f4", min=[float(t.min())], max=[float(t.max())])
            if alvo == "rotation":
                saida = guardar(np.round(np.clip(v, -1, 1) * 32767), "<i2", normalized=True)
            else:
                saida = guardar(v, "<f4")
            amostras.append({"input": entradas[constante], "output": saida})
            saidas.append({"sampler": len(amostras) - 1, "target": {"node": no, "path": alvo}})
        if not saidas:
            return
        views = {tipo: self._view(bytes(b)) for tipo, b in blocos.items() if b}
        base = len(self.doc.get("accessors", []))
        for a, tipo in acessores:
            self.novo("accessors", {"bufferView": views[tipo], **a})
        for a in amostras:
            a["input"] += base
            a["output"] += base
        self.novo("animations", {"name": nome, "samplers": amostras, "channels": saidas})

    def bytes(self) -> bytes:
        self.bin += b"\0" * (-len(self.bin) % 4)
        self.doc["buffers"] = [{"byteLength": len(self.bin)}]
        j = json.dumps(self.doc, ensure_ascii=False, separators=(",", ":")).encode()
        j += b" " * (-len(j) % 4)
        return (struct.pack("<4sII", b"glTF", 2, 28 + len(j) + len(self.bin))
                + struct.pack("<I4s", len(j), b"JSON") + j
                + struct.pack("<I4s", len(self.bin), b"BIN\0") + self.bin)


def quaternios(q: np.ndarray) -> np.ndarray:
    """Normaliza e evita trocas de sinal, que fariam a interpolação dar a volta longa."""
    n = np.linalg.norm(q, axis=1, keepdims=True)
    q = np.where(n > 1e-8, q / np.maximum(n, 1e-8), [0, 0, 0, 1])
    if len(q) > 1:
        q[1:] *= np.cumprod(np.where((q[1:] * q[:-1]).sum(1) < 0, -1, 1))[:, None]
    return q


def ler_acessor(g: Glb, i: int) -> np.ndarray:
    a = g.doc["accessors"][i]
    v = g.doc["bufferViews"][a["bufferView"]]
    tipo = {5126: "<f4", 5125: "<u4", 5123: "<u2", 5122: "<i2", 5121: "<u1"}[a["componentType"]]
    n = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4, "MAT4": 16}[a["type"]]
    tam = n * int(tipo[2])
    passo = v.get("byteStride") or tam
    ini = v.get("byteOffset", 0) + a.get("byteOffset", 0)
    bruto = np.frombuffer(g.bin, "u1", passo * (a["count"] - 1) + tam, ini)
    linhas = np.lib.stride_tricks.as_strided(bruto, (a["count"], tam), (passo, 1))
    r = np.ascontiguousarray(linhas).view(tipo)
    if a.get("normalized") and tipo != "<f4":
        r = (r / np.iinfo(tipo).max).astype("<f4")
    return r.reshape(-1) if n == 1 else r


def compactar_animacao(dados: bytes) -> bytes:
    """Regrava um GLB que só tem animação no formato enxuto de `Glb.animacao`."""
    v = Glb.ler(dados)
    if v.doc.get("meshes") or not v.doc.get("animations"):
        return dados
    g = Glb({k: v.doc[k] for k in ("asset", "scene", "scenes", "nodes") if k in v.doc})
    for a in v.doc["animations"]:
        am = a["samplers"]
        tempos = max((ler_acessor(v, i) for i in {x["input"] for x in am}), key=len)
        g.animacao(a["name"], tempos, [(c["target"]["node"], c["target"]["path"],
                                        ler_acessor(v, am[c["sampler"]]["output"])) for c in a["channels"]])
    return g.bytes()
