"""cenas.py — cenários (mapas inteiros num GLB só) e personagens (peças do mesmo esqueleto reunidas)."""
from __future__ import annotations

import hashlib
import json
import re
import struct
from pathlib import Path

import numpy as np

from glb import Glb

CENA_MAX = 400 * 1024**2  # acima disso o navegador não abre
PECAS_MIN = 3
OSSOS_MIN = 15
_CEU = re.compile(r"sky(box|sphere|dome)?(_|$|\d)|skysphere|^sm_sky", re.I)
_PASTA_PERSONAGEM = re.compile(r"^(characters?|personagens?|npcs?|monsters?|creatures?|enem(y|ies)|hero(es)?|bosse?s?|pawns?|people)$", re.I)
_NAO_PERSONAGEM = re.compile(r"^(items?|props?|weapons?|equipments?|vehicles?|bake|common|shared)$", re.I)
_ALTERNATIVA = re.compile(r"_(open|half|broken|damaged?)(_|$)", re.I)


# ------------------------------------------------------------ montagem do cenário

class Montagem:
    """Junta vários GLBs num só, sem repetir malhas nem imagens."""

    def __init__(self, material=None):
        self.material, self._feitos, self._prontas = material, {}, {}
        self.g = Glb()
        self.g.doc["nodes"] = []
        self._imagens: dict[bytes, int] = {}
        self._modelos: dict[tuple, list] = {}
        self.pecas = 0

    def _importar(self, arq: Path) -> list[tuple[int, np.ndarray]]:
        """Copia as malhas do arquivo e devolve [(malha, matriz do nó)]."""
        o, g = Glb.ler(arq.read_bytes()), self.g
        views: dict[int, int] = {}

        def view(i):
            if i not in views:
                v = o.doc["bufferViews"][i]
                ini = v.get("byteOffset", 0)
                views[i] = g._view(bytes(o.bin[ini:ini + v["byteLength"]]),
                                   **{k: x for k, x in v.items() if k in ("target", "byteStride")})
            return views[i]
        acess: dict[int, int] = {}

        def acessor(i):
            if i not in acess:
                a = o.doc["accessors"][i]
                acess[i] = g.novo("accessors", {**a, "bufferView": view(a["bufferView"])})
            return acess[i]
        texturas = []
        for t in o.doc.get("textures", []):
            im = o.doc["images"][t["source"]]
            v = o.doc["bufferViews"][im["bufferView"]]
            ini = v.get("byteOffset", 0)
            bruto = bytes(o.bin[ini:ini + v["byteLength"]])
            k = hashlib.md5(bruto).digest()
            if k not in self._imagens:
                self._imagens[k] = g.novo("textures", {"source": g.novo(
                    "images", {"bufferView": g._view(bruto), "mimeType": im["mimeType"]})})
            texturas.append(self._imagens[k])
        base_mat = len(g.doc.get("materials", []))
        for m in o.doc.get("materials", []):
            m = json.loads(json.dumps(m))
            for t in (m.get("pbrMetallicRoughness", {}).get("baseColorTexture"), m.get("normalTexture"),
                      m.get("emissiveTexture")):
                if t:
                    t["index"] = texturas[t["index"]]
            m["doubleSided"] = "alphaMode" in m  # parede de um lado só deixa ver o interior das salas por fora
            g.novo("materials", m)
        if ext := o.doc.get("extensionsUsed"):
            g.doc["extensionsUsed"] = sorted(set(ext) | set(g.doc.get("extensionsUsed", [])))
        malhas = [g.novo("meshes", {"name": m.get("name", ""), "primitives": [
            {**{k: v for k, v in p.items() if k in ("mode",)},
             "attributes": {a: acessor(i) for a, i in p["attributes"].items() if a not in ("JOINTS_0", "WEIGHTS_0")},
             **({"indices": acessor(p["indices"])} if "indices" in p else {}),
             **({"material": p["material"] + base_mat} if "material" in p else {})} for p in m["primitives"]]})
            for m in o.doc["meshes"]]
        saida, nos = [], o.doc["nodes"]
        pilha = [(i, np.eye(4)) for i in o.doc["scenes"][o.doc.get("scene", 0)]["nodes"]]
        while pilha:
            i, pai = pilha.pop()
            m = pai @ matriz_no(nos[i])
            if "mesh" in nos[i]:  # malha com esqueleto fica na pose de repouso, sem a matriz do nó
                saida.append((malhas[nos[i]["mesh"]], np.eye(4) if "skin" in nos[i] else m))
            pilha += [(f, m) for f in nos[i].get("children", [])]
        return saida

    def _variante(self, malha: int, trocas: dict[str, str]) -> int:
        """Mesma geometria com outros materiais. trocas: {nome do material original: material do mapa}."""
        g = self.g
        prims = []
        for p in g.doc["meshes"][malha]["primitives"]:
            novo = trocas.get(g.doc["materials"][p["material"]]["name"].lower()) if "material" in p else None
            if novo:
                if novo not in self._feitos:
                    m = self.material(g, novo, self._prontas)
                    m["doubleSided"] = "alphaMode" in m
                    self._feitos[novo] = g.novo("materials", m)
                p = {**p, "material": self._feitos[novo]}
            prims.append(p)
        return g.novo("meshes", {"name": g.doc["meshes"][malha]["name"], "primitives": prims})

    def por(self, arq: Path, matriz: np.ndarray, nome: str, trocas: dict[str, str] | None = None) -> bool:
        k = arq, tuple(sorted((trocas or {}).items()))
        if k not in self._modelos:
            if (arq, ()) not in self._modelos:
                if len(self.g.bin) + arq.stat().st_size > CENA_MAX:
                    return False
                self._modelos[arq, ()] = self._importar(arq)
            if trocas:
                self._modelos[k] = [(self._variante(i, trocas), m) for i, m in self._modelos[arq, ()]]
        for malha, local in self._modelos[k]:
            m = matriz @ local
            if not np.isfinite(m).all() or abs(np.linalg.det(m[:3, :3])) < 1e-12:
                continue
            i = self.g.novo("nodes", {"name": nome, "mesh": malha, "matrix": m.T.reshape(-1).tolist()})
            self.g.doc["scenes"][0]["nodes"].append(i)
        self.pecas += 1
        return True


def matriz_no(no: dict) -> np.ndarray:
    if "matrix" in no:
        return np.array(no["matrix"], dtype=np.float64).reshape(4, 4).T
    m = np.eye(4)
    x, y, z, w = no.get("rotation", (0, 0, 0, 1))
    m[:3, :3] = np.array([[1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
                          [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
                          [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)]]) * no.get("scale", (1, 1, 1))
    m[:3, 3] = no.get("translation", (0, 0, 0))
    return m


# ------------------------------------------------------------ mapas da Unreal

_TROCA = np.array([[1, 0, 0, 0], [0, 0, 1, 0], [0, 1, 0, 0], [0, 0, 0, 1]], dtype=np.float64)  # Z para cima -> Y para cima


def _xyz(d, padrao, chaves=("X", "Y", "Z")):
    return [float(d.get(k, padrao)) for k in chaves] if isinstance(d, dict) else [padrao] * len(chaves)


def _rotador(d) -> np.ndarray:
    p, y, r = np.radians(_xyz(d, 0, ("Pitch", "Yaw", "Roll")))
    sp, cp, sy, cy, sr, cr = np.sin(p), np.cos(p), np.sin(y), np.cos(y), np.sin(r), np.cos(r)
    return np.array([[cp * cy, cp * sy, sp],
                     [sr * sp * cy - cr * sy, sr * sp * sy + cr * cy, -sr * cp],
                     [-(cr * sp * cy + sr * sy), cy * sr - cr * sp * sy, cr * cp]]).T


def _local(p: dict) -> np.ndarray:
    m = np.eye(4)
    m[:3, :3] = _rotador(p.get("RelativeRotation")) * _xyz(p.get("RelativeScale3D"), 1)
    m[:3, 3] = _xyz(p.get("RelativeLocation"), 0)
    return m


def _alvo(ref) -> tuple[str, int] | None:
    """{"ObjectPath": "Pasta/Mapa.12"} -> ("pasta/mapa", 12)."""
    cam = ref.get("ObjectPath") if isinstance(ref, dict) else None
    pacote, _, n = (cam or "").rpartition(".")
    return (pacote.lower(), int(n)) if pacote and n.isdigit() else None


class Mapa:
    """Lê o JSON de um .umap (CUE4Parse) e devolve as malhas com a posição no mundo."""

    def __init__(self, nome: str, exportados: list, blueprints: dict[str, list]):
        self.nome, self.ex, self.bp = nome.lower(), exportados, blueprints

    @staticmethod
    def dependencias(exportados: list) -> set[str]:
        return {a[0] for x in exportados if (a := _alvo(x.get("Template")))}

    def _props(self, x: dict, nivel=0) -> dict:
        a = _alvo(x.get("Template"))
        base = {}
        if a and nivel < 5:
            lista = self.ex if a[0] == self.nome else self.bp.get(a[0], [])
            if a[1] < len(lista) and lista[a[1]] is not x:
                base = self._props(lista[a[1]], nivel + 1)
        return {**base, **(x.get("Properties") or {})}

    def _daqui(self, ref) -> int | None:
        a = _alvo(ref)
        return a[1] if a and a[0] == self.nome and a[1] < len(self.ex) else None

    def _mundo(self, i: int, nivel=0) -> np.ndarray:
        if i not in self._cache:
            p = self._props(self.ex[i])
            pai = self._daqui(p.get("AttachParent"))
            if pai is None and (dono := self._daqui(self.ex[i].get("Outer"))) is not None:
                pai = self._daqui((self.ex[dono].get("Properties") or {}).get("RootComponent"))
            m = _local(p)
            self._cache[i] = self._mundo(pai, nivel + 1) @ m if pai not in (None, i) and nivel < 40 else m
        return self._cache[i]

    def _material(self, ref, nivel=0) -> str | None:
        """Caminho do material; se for um criado dentro do mapa, o do material de origem dele."""
        if (i := self._daqui(ref)) is not None:
            return self._material((self.ex[i].get("Properties") or {}).get("Parent"), nivel + 1) if nivel < 4 else None
        a = _alvo(ref)
        return a[0] if a else None

    def pecas(self):
        """Gera (pacote da malha, matriz glTF, nome, materiais trocados no mapa, por posição)."""
        self._cache: dict[int, np.ndarray] = {}
        for i, x in enumerate(self.ex):
            if not x.get("Type", "").endswith("MeshComponent"):
                continue
            p = self._props(x)
            malha = p.get("StaticMesh") or p.get("SkeletalMesh")
            if not (a := _alvo(malha)) or p.get("bVisible") is False or p.get("bHiddenInGame"):
                continue
            nome = a[0].rsplit("/", 1)[-1]
            dono = self._daqui(x.get("Outer"))
            if _CEU.search(nome) or dono is not None and (self.ex[dono].get("Properties") or {}).get("bHidden"):
                continue
            m = self._mundo(i)
            trocas = [self._material(r) for r in p.get("OverrideMaterials") or []]
            copias = [np.eye(4)]
            if "Instanced" in x["Type"]:
                dados = x.get("PerInstanceSMData") or p.get("PerInstanceSMData") or []
                copias = [c for d in dados if (c := _instancia(d)) is not None]
            for c in copias:
                w = _TROCA @ m @ c @ _TROCA
                w[:3, 3] *= 0.01
                yield a[0], w, nome, trocas


def _instancia(d: dict) -> np.ndarray | None:
    t = d.get("TransformData", d)
    if "Translation" not in t:
        return None
    m = matriz_no({"rotation": _xyz(t.get("Rotation"), 0, ("X", "Y", "Z", "W")), "scale": _xyz(t.get("Scale3D"), 1)})
    m[:3, 3] = _xyz(t["Translation"], 0)
    return m


# ------------------------------------------------------------ personagens

def _cabecalho(p: Path) -> dict:
    with open(p, "rb") as f:
        n = struct.unpack("<4sIIII", f.read(20))[3]
        return json.loads(f.read(n))


def _dono(pastas: list[str]) -> int | None:
    """Índice da pasta com o nome do personagem: .../Characters/Monster/Hound/Mesh -> Hound."""
    i = next((k for k, p in enumerate(pastas) if _PASTA_PERSONAGEM.match(p)), None)
    if i is None:
        return None
    while i < len(pastas) and _PASTA_PERSONAGEM.match(pastas[i]):
        i += 1
    return i if i < len(pastas) and not any(_NAO_PERSONAGEM.match(p) for p in pastas[i:i + 1]) else None


def personagens(registros: list[dict], saida: Path):
    """Gera (nome, origem, descrição) de cada personagem achado entre os modelos com esqueleto."""
    grupos: dict[tuple, list] = {}
    for r in registros:
        if r["categoria"] != "modelos" or r["tipo"] != "glb":
            continue
        d = _cabecalho(saida / r["rel"])
        ossos = max((len(s["joints"]) for s in d.get("skins", [])), default=0)
        if not ossos:
            continue
        pak, sep, pacote = r["origem"].partition("::")
        pastas = pacote.split("/")[:-1]
        k = _dono(pastas) if sep else None
        if k is not None and not re.match(r"(mesh(es)?|models?|anims?|animations?|textures?)$", pastas[k], re.I):
            base = "/".join(pastas[:k + 1])
            grupos.setdefault((pak + "::" + base, pastas[k]), []).append((r, ossos, "/".join(pastas[k + 1:])))
        elif ossos >= OSSOS_MIN and not any(_NAO_PERSONAGEM.match(p) for p in pastas):
            grupos[r["origem"] + "|" + r["rel"], r["nome"].rsplit(".", 1)[0]] = [(r, ossos, "")]
    for (origem, nome), itens in sorted(grupos.items(), key=lambda x: x[0]):
        if max(o for _, o, _ in itens) < OSSOS_MIN:
            continue
        conjuntos: dict[str, list] = {}
        for r, _, sub in itens:
            conjuntos.setdefault(_conjunto(sub), []).append(r)
        # Abre vestido: corpo, cabelo e a roupa mais completa; o resto fica na lista para ligar.
        roupas = [c for c in conjuntos if c.lower().startswith(("suit", "cloth", "outfit", "costume", "armor", "skin"))]
        principal = max(roupas, key=lambda c: len(conjuntos[c]), default=None)
        pecas = []
        for c, rs in sorted(conjuntos.items(), key=lambda x: (x[0] in roupas, x[0])):
            for r in rs:
                curto = r["nome"].rsplit(".", 1)[0]
                pecas.append({"rel": r["rel"], "nome": curto, "grupo": c, "ligada":
                              (c not in roupas or c == principal) and not _ALTERNATIVA.search(curto)})
        yield nome, origem.split("|")[0], {"nome": nome, "pasta": origem.split("|")[0], "pecas": pecas}


def _conjunto(sub: str) -> str:
    partes = [p for p in sub.split("/") if p.lower() not in ("mesh", "meshes", "")]
    return " / ".join(partes[:2]) or "Corpo"
