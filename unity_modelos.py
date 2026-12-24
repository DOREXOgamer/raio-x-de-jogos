"""unity_modelos.py — modelos 3D (GLB com textura, esqueleto e animação) e animações de sprites da Unity.

A Unity usa eixos de mão esquerda e o glTF de mão direita: tudo é espelhado em X.
"""
from __future__ import annotations

import re
import zlib
from collections import Counter

import numpy as np

from glb import Glb, quaternios

QUADROS_MAX = 1800
CLIPES_MAX = 60
CENA_NOS_MAX = 60000
CENA_BYTES_MAX = 300 * 1024**2
TERRENO_LADO = 256
NOS_MAX = 4000
_COR = ("_MainTex", "_BaseMap", "_BaseColorMap", "_BaseTex", "_Albedo", "_AlbedoMap", "_DiffuseMap", "_Diffuse",
        "_MainTexture", "_BaseColor")
_NAO_COR = re.compile(r"norm|bump|metal|mask|rough|spec|occl|emis|detail|noise|height|parallax|ramp|cube|light|_ao", re.I)
_GENERICO = re.compile(r"(lod_?\d*|offset|root|model|mesh|geo|rig|visual|body|graphics|gameobject)( ?\(\d+\))?$", re.I)
_RE_LOD = re.compile(r"_?LOD_?([1-9])\b", re.I)
_CEU = re.compile(r"sky ?(box|dome|sphere)", re.I)


def chave(ptr_ou_obj) -> tuple[str, int]:
    o = ptr_ou_obj
    if callable(getattr(o, "deref", None)):  # o leitor de objetos devolve None para qualquer nome
        try:
            o = o.deref()
        except (FileNotFoundError, KeyError, ValueError):  # aponta para um pacote que não veio
            return f"?{o.m_FileID}", o.m_PathID
    return (getattr(o.assets_file, "name", "") or "").lower(), o.path_id


# --------------------------------------------------------------- curvas

def _streamed(clip) -> dict[int, tuple[np.ndarray, np.ndarray]]:
    """Curva -> (tempos, coeficientes cúbicos)."""
    d = np.array(clip.data, dtype=np.uint32)
    f = d.view(np.float32)
    curvas: dict[int, list] = {}
    i = 0
    while i + 2 <= len(d):
        t, n = float(f[i]), int(d[i + 1])
        i += 2
        for k in range(n):
            p = i + 5 * k
            curvas.setdefault(int(d[p]), []).append((t, f[p + 1:p + 5]))
        i += 5 * n
    return {c: (np.array([k[0] for k in ks]), np.array([k[1] for k in ks], dtype=np.float64))
            for c, ks in curvas.items()}


def _largura(b) -> int:
    if (b.typeID or b.classID or 0) == 4:
        return {1: 3, 2: 4, 3: 3, 4: 3}.get(b.attribute, 1)
    return 1


def _clipe(clip):
    dados = clip.m_MuscleClip.m_Clip
    return getattr(dados, "data", dados)


class _Amostras:
    def __init__(self, clip):
        m, c = clip.m_MuscleClip, _clipe(clip)
        self.inicio = m.m_StartTime
        duracao = max(0.0, m.m_StopTime - m.m_StartTime)
        fps = min(clip.m_SampleRate or 30, 30)
        n = min(QUADROS_MAX, int(np.ceil(duracao * fps - 1e-4)) + 1)
        self.t = np.linspace(0, duracao, n) if n > 1 else np.zeros(1)
        self.streamed = _streamed(c.m_StreamedClip)
        total = sum(_largura(b) for b in clip.m_ClipBindingConstant.genericBindings)
        self.densas = c.m_DenseClip.m_CurveCount
        self.constantes = np.array(c.m_ConstantClip.data if c.m_ConstantClip else [], dtype=np.float64)
        # Versões recentes separam as curvas discretas da contagem; o que sobra é sempre o início.
        self.n_streamed = max(c.m_StreamedClip.curveCount, total - self.densas - len(self.constantes))
        self.d = c.m_DenseClip
        self.grade = np.array(self.d.m_SampleArray, dtype=np.float64)
        self.grade = self.grade.reshape(-1, self.densas) if self.densas else None

    def curva(self, i: int) -> np.ndarray:
        t = self.t + self.inicio
        if i < self.n_streamed:
            if i not in self.streamed:
                return np.zeros(len(t))
            ks, co = self.streamed[i]
            ks = np.clip(ks, self.inicio - 1, None)  # a primeira chave vem em -infinito
            j = np.clip(np.searchsorted(ks, t + 1e-6, "right") - 1, 0, None)
            dt = np.maximum(t - ks[j], 0)
            return ((co[j, 0] * dt + co[j, 1]) * dt + co[j, 2]) * dt + co[j, 3]
        i -= self.n_streamed
        if i < self.densas:
            x = np.clip((t - self.d.m_BeginTime) * self.d.m_SampleRate, 0, len(self.grade) - 1)
            return np.interp(x, np.arange(len(self.grade)), self.grade[:, i])
        i -= self.densas
        return np.full(len(t), self.constantes[i] if i < len(self.constantes) else 0.0)


def _euler(g: np.ndarray) -> np.ndarray:
    """Graus na ordem Z, X, Y da Unity -> quaternio."""
    (sx, sy, sz), (cx, cy, cz) = np.sin(np.radians(g) / 2).T, np.cos(np.radians(g) / 2).T
    return np.stack([cy * sx * cz + sy * cx * sz, sy * cx * cz - cy * sx * sz,
                     cy * cx * sz - sy * sx * cz, cy * cx * cz + sy * sx * sz], 1)


def _curvas_legado(lista, campo, larg, duracao, t):
    for c in lista or []:
        ks = c.curve.m_Curve
        if ks:
            x = np.array([k.time for k in ks])
            v = np.array([[getattr(k.value, e) for e in "xyzw"[:larg]] for k in ks], dtype=np.float64)
            v = quaternios(v) if larg == 4 else v
            yield zlib.crc32(c.path.encode()), campo, np.stack([np.interp(t, x, v[:, i]) for i in range(larg)], 1)


def curvas_transform(clip):
    """(tempos, [(crc do caminho, campo, valores já em glTF)], tem_músculos)."""
    saida, musculos = [], False
    if clip.m_MuscleClip and clip.m_ClipBindingConstant and not clip.m_Legacy:
        a, i = _Amostras(clip), 0
        t = a.t
        for b in clip.m_ClipBindingConstant.genericBindings:
            n = _largura(b)
            tipo = b.typeID or b.classID or 0
            if tipo == 4 and b.attribute in (1, 2, 3, 4):
                v = np.stack([a.curva(i + k) for k in range(n)], 1)
                if b.attribute == 4:
                    v = _euler(v)
                saida.append((b.path & 0xFFFFFFFF, {1: "translation", 3: "scale"}.get(b.attribute, "rotation"), v))
            elif tipo == 95:
                musculos = True
            i += n
    else:
        fim = max((k.time for l in (clip.m_RotationCurves, clip.m_PositionCurves, clip.m_ScaleCurves, clip.m_EulerCurves)
                   for c in l or [] for k in c.curve.m_Curve[-1:]), default=0)
        t = np.linspace(0, fim, min(QUADROS_MAX, int(fim * 30) + 2))
        for lista, campo, larg in ((clip.m_PositionCurves, "translation", 3), (clip.m_RotationCurves, "rotation", 4),
                                   (clip.m_ScaleCurves, "scale", 3)):
            saida += _curvas_legado(lista, campo, larg, fim, t)
        saida += [(p, "rotation", _euler(v)) for p, _, v in _curvas_legado(clip.m_EulerCurves, "e", 3, fim, t)]
    pronto = []
    for p, campo, v in saida:
        v = np.nan_to_num(v)
        if campo == "translation":
            v = v * [-1, 1, 1]
        elif campo == "rotation":
            v = quaternios(v * [1, -1, -1, 1])
        pronto.append((p, campo, v))
    return t, pronto, musculos


# ------------------------------------------------------ animações de sprites

def imagem_sprite(s):
    try:
        return s.image
    except AssertionError:  # Unity 5: sprite sem malha própria; recorta o retângulo da textura
        t, r = s.m_RD.texture.read().image, s.m_RD.textureRect
        return t.crop((round(r.x), round(t.height - r.y - r.height), round(r.x + r.width), round(t.height - r.y)))


def _fps_quadros(clip):
    """[(tempo, índice no mapa de objetos)] de cada curva de sprites do clipe."""
    c, i = _clipe(clip), 0
    curvas = _streamed(c.m_StreamedClip)
    for b in clip.m_ClipBindingConstant.genericBindings:
        if b.isPPtrCurve and i in curvas:
            t, co = curvas[i]
            yield [(max(float(x), 0.0), int(round(v))) for x, v in zip(t, co[:, 3])]
        i += _largura(b)


def animacoes_sprites(clip):
    """Lista de (quadros PIL alinhados pelo pivô, durações em ms)."""
    if not (clip.m_ClipBindingConstant and clip.m_ClipBindingConstant.pptrCurveMapping):
        return []
    mapa = clip.m_ClipBindingConstant.pptrCurveMapping
    fim = clip.m_MuscleClip.m_StopTime
    saidas = []
    for chaves in _fps_quadros(clip):
        chaves = [(t, i) for t, i in chaves if 0 <= i < len(mapa) and mapa[i].m_PathID]
        usados = {}
        for i in {i for _, i in chaves}:
            o = mapa[i].deref()
            if o.type.name != "Sprite":
                break
            s = o.read()
            pv, r, off = s.m_Pivot, s.m_Rect, s.m_RD.textureRectOffset
            img = imagem_sprite(s).convert("RGBA")
            # Canto inferior esquerdo da imagem em relação ao pivô, em pixels.
            usados[i] = img, off.x - r.width * (pv.x if pv else .5), off.y - r.height * (pv.y if pv else .5)
        else:
            if len(usados) > 1:
                saidas.append(_montar_quadros(usados, chaves, fim))
    return saidas


def _montar_quadros(usados, chaves, fim):
    from PIL import Image
    x0 = min(x for _, x, _ in usados.values())
    y1 = max(y + im.height for im, _, y in usados.values())
    larg = int(np.ceil(max(x + im.width for im, x, _ in usados.values()) - x0))
    alt = int(np.ceil(y1 - min(y for _, _, y in usados.values())))
    if larg * alt > 4096 * 4096:
        raise ValueError("animação de sprites grande demais")
    quadros, tempos = [], []
    for k, (t, i) in enumerate(chaves[:QUADROS_MAX]):
        prox = chaves[k + 1][0] if k + 1 < len(chaves) else max(fim, t + 1 / 30)
        if prox - t < 1e-3:
            continue
        im, x, y = usados[i]
        q = Image.new("RGBA", (larg, alt))
        q.paste(im, (round(x - x0), round(y1 - y - im.height)))
        quadros.append(q)
        tempos.append(max(10, round((prox - t) * 1000)))
    return quadros, tempos


# --------------------------------------------------------------- modelos

class Modelos:
    """Exporta os modelos de um arquivo Unity. `feitas` guarda as malhas já salvas no jogo todo."""

    def __init__(self, feitas: set, verificar=lambda: None):
        self.feitas = feitas
        self.verificar = verificar
        self.humanoides: Counter = Counter()
        self._cache: dict = {}

    def _ler(self, ptr):
        if not ptr or not ptr.m_PathID:
            return None
        try:
            o = ptr.deref()
            k = id(o)
            if k not in self._cache:
                self._cache[k] = (o, o.read())  # guarda o para o id não ser reaproveitado
            return self._cache[k][1]
        except (FileNotFoundError, KeyError, ValueError):
            return None

    def exportar(self, objetos):
        """Gera (nome, bytes do GLB, nº de animações, exceção ou None)."""
        por_tipo: dict[str, list] = {}
        for o in objetos:
            por_tipo.setdefault(o.type.name, []).append(o)
        for ger in (self._personagens, self._estaticos, self._soltas):
            yield from ger(por_tipo)

    def _tentar(self, nome, fn):
        self.verificar()
        try:
            r = fn()
            return (nome, *r, None) if r else None
        except Exception as e:
            if type(e).__name__ == "Cancelado":
                raise
            return nome, b"", 0, e

    # ---- hierarquia

    def _componentes(self, go) -> dict[str, list]:
        r: dict[str, list] = {}
        for c in go.m_Component:
            p = getattr(c, "component", None) or c[1]
            try:
                r.setdefault(p.deref().type.name, []).append(p)
            except (FileNotFoundError, KeyError, ValueError):
                pass
        return r

    def _transform(self, go):
        c = self._componentes(go)
        return next((self._ler(p) for t in ("Transform", "RectTransform") for p in c.get(t, [])), None)

    def _personagens(self, por_tipo):
        raizes = {}
        for o in por_tipo.get("SkinnedMeshRenderer", []):
            try:
                r = o.read()
                t = self._transform(self._ler(r.m_GameObject))
                raiz, animada = t, None
                while t is not None:
                    raiz = t
                    comps = self._componentes(self._ler(t.m_GameObject))
                    if animada is None and ("Animator" in comps or "Animation" in comps):
                        animada = t
                    t = self._ler(t.m_Father)
                raiz = animada or raiz
                raizes.setdefault(id(raiz), raiz)
            except Exception as e:
                yield "SkinnedMeshRenderer", b"", 0, e
        for raiz in raizes.values():
            t = raiz
            while (nome := self._ler(t.m_GameObject).m_Name) and _GENERICO.match(nome) and (p := self._ler(t.m_Father)):
                t = p  # "LOD1" não diz nada; o nome do objeto acima diz
            if r := self._tentar(nome, lambda: self._hierarquia(raiz)):
                yield r

    def _hierarquia(self, raiz):
        g = Glb()
        nos, indice, caminhos, malhas = [], {}, {}, []
        pilha = [(raiz, "", None)]
        while pilha:
            t, caminho, pai = pilha.pop()
            go = self._ler(t.m_GameObject)
            if go is None or len(nos) >= NOS_MAX:
                continue
            i = len(nos)
            p, q, s = t.m_LocalPosition, t.m_LocalRotation, t.m_LocalScale
            no = {"name": go.m_Name, "rotation": quaternios(np.array([[q.x, -q.y, -q.z, q.w]]))[0].tolist(),
                  "translation": [-p.x, p.y, p.z], "scale": [s.x, s.y, s.z]}
            if pai is None:
                no["translation"] = [0, 0, 0]
            else:
                nos[pai].setdefault("children", []).append(i)
            nos.append(no)
            indice[t.object_reader.assets_file, t.object_reader.path_id] = i
            caminhos.setdefault(zlib.crc32(caminho.encode()), i)
            comps = self._componentes(go)
            for tipo in ("SkinnedMeshRenderer", "MeshRenderer"):
                for r in comps.get(tipo, []):
                    r = self._ler(r)
                    filtro = self._ler(comps["MeshFilter"][0]) if tipo == "MeshRenderer" and "MeshFilter" in comps else r
                    if r is not None and getattr(filtro, "m_Mesh", None) and filtro.m_Mesh.m_PathID:
                        malhas.append((i, go, r, filtro.m_Mesh))
            for f in reversed(t.m_Children):
                if (f := self._ler(f)) is not None:
                    nome = self._ler(f.m_GameObject)
                    if nome is not None:
                        pilha.append((f, f"{caminho}/{nome.m_Name}" if caminho else nome.m_Name, i))
        ativas = [m for m in malhas if m[1].m_IsActive]
        malhas = [m for m in ativas or malhas if not _RE_LOD.search(m[1].m_Name)] or malhas
        assinatura = ("hier", frozenset(chave(m[3]) for m in malhas))
        if assinatura in self.feitas:
            return None
        g.doc["nodes"] = nos
        g.doc["scenes"][0]["nodes"] = [0]
        usadas = 0
        texturas: dict = {}
        for i, go, r, ptr in malhas:
            mesh = self._ler(ptr)
            ossos = [indice.get(self._id(b)) for b in getattr(r, "m_Bones", None) or []]
            poses = (mesh.m_BindPose or []) if mesh is not None else []
            pele = bool(ossos) and None not in ossos and len(ossos) <= len(poses)
            if mesh is None or (m := self._malha(g, mesh, r.m_Materials, texturas, len(ossos) if pele else 0)) is None:
                continue
            usadas += 1
            self.feitas.add(chave(ptr))
            if pele:
                ibm = np.array([[getattr(b, f"e{l}{c}") for c in range(4) for l in range(4)] for b in poses[:len(ossos)]],
                               dtype="<f4").reshape(-1, 4, 4)
                ibm[:, 0, :] *= -1
                ibm[:, :, 0] *= -1
                pele_i = g.novo("skins", {"joints": ossos, "inverseBindMatrices": g.dados(ibm.reshape(-1, 16))})
                # Malha com pele ignora o próprio nó; fica na raiz da cena.
                no = g.novo("nodes", {"name": go.m_Name + "_malha", "mesh": m, "skin": pele_i})
                g.doc["scenes"][0]["nodes"].append(no)
            else:
                nos[i]["mesh"] = m
        if not usadas:
            return None
        self.feitas.add(assinatura)
        n = self._animar(g, raiz, caminhos)
        return g.bytes(), n

    @staticmethod
    def _id(ptr):
        try:
            o = ptr.deref()
            return o.assets_file, o.path_id
        except (FileNotFoundError, KeyError, ValueError):
            return None

    # ---- animação

    def _clipes(self, raiz) -> list:
        comps = self._componentes(self._ler(raiz.m_GameObject))
        ptrs = []
        for p in comps.get("Animator", []):
            c = self._ler(self._ler(p).m_Controller)
            if c is not None and hasattr(c, "m_Clips"):
                ptrs += [x.m_OverrideClip for x in c.m_Clips]
                c = self._ler(c.m_Controller)
            ptrs += getattr(c, "m_AnimationClips", None) or []
        for p in comps.get("Animation", []):
            a = self._ler(p)
            ptrs += [a.m_Animation, *a.m_Animations]
        vistos, r = set(), []
        for p in ptrs:
            if p.m_PathID and (k := self._id(p)) and k not in vistos:
                vistos.add(k)
                r.append(p)
        return r

    def _animar(self, g: Glb, raiz, caminhos) -> int:
        for p in self._clipes(raiz)[:CLIPES_MAX]:
            self.verificar()
            clip = self._ler(p)
            if clip is None:
                continue
            t, curvas, musculos = curvas_transform(clip)
            canais, vistos = [], set()
            for h, campo, v in curvas:
                no = caminhos.get(h)
                if no is not None and (no, campo) not in vistos and not (no == 0 and campo == "translation"):
                    vistos.add((no, campo))
                    canais.append((no, campo, v))
            if canais:
                g.animacao(clip.m_Name, t, canais)
            elif musculos:
                self.humanoides[clip.m_Name] += 1
        return len(g.doc.get("animations", []))

    # ---- malhas e materiais

    # ---- cenários

    def cena(self, objetos) -> tuple[bytes, int, Counter] | None:
        """Monta um arquivo de fase (level*) inteiro: (GLB, nº de objetos, o que ficou de fora)."""
        raizes = []
        for o in objetos:
            if o.type.name in ("Transform", "RectTransform"):
                t = o.read()
                if not t.m_Father.m_PathID:
                    raizes.append(t)
        g, fora = Glb(), Counter()
        nos: list[dict] = []
        topo, texturas, geos, prontas = [], {}, {}, {}
        usadas = 0
        pilha = [(t, None) for t in reversed(raizes)]
        while pilha:
            self.verificar()
            t, pai = pilha.pop()
            go = self._ler(t.m_GameObject)
            if go is None or not go.m_IsActive:
                continue
            if len(nos) >= CENA_NOS_MAX:
                fora["objetos além do limite"] += 1
                continue
            i, p, q, s = len(nos), t.m_LocalPosition, t.m_LocalRotation, t.m_LocalScale
            nos.append({"name": go.m_Name, "translation": [-p.x, p.y, p.z], "scale": [s.x, s.y, s.z],
                        "rotation": quaternios(np.array([[q.x, -q.y, -q.z, q.w]]))[0].tolist()})
            (topo if pai is None else nos[pai].setdefault("children", [])).append(i)
            pilha += [(f, i) for f in (self._ler(f) for f in reversed(t.m_Children)) if f is not None]
            if _RE_LOD.search(go.m_Name) or _CEU.search(go.m_Name):
                continue
            comps = self._componentes(go)
            for tipo in ("MeshRenderer", "SkinnedMeshRenderer", "Terrain"):
                for ptr in comps.get(tipo, []):
                    try:
                        r = self._ler(ptr)
                        if r is None or getattr(r, "m_Enabled", 1) in (0, False):
                            continue
                        if len(g.bin) > CENA_BYTES_MAX:
                            fora["peças além do limite de tamanho"] += 1
                            continue
                        if tipo == "Terrain":
                            m, solta = self._terreno(g, r), False
                        else:
                            m, solta = self._peca(g, r, comps, texturas, geos, prontas)
                    except (FileNotFoundError, KeyError, ValueError, AttributeError, AssertionError, IndexError, TypeError) as e:
                        fora[f"{tipo}: {type(e).__name__}"] += 1
                        continue
                    if m is None:
                        fora["peças sem malha no arquivo"] += 1
                    else:
                        usadas += 1
                        if solta:  # os vértices já estão na posição do mundo
                            topo.append(len(nos))
                            nos.append({"name": go.m_Name, "mesh": m})
                        elif "mesh" in nos[i]:
                            nos[i].setdefault("children", []).append(len(nos))
                            nos.append({"name": go.m_Name, "mesh": m})
                        else:
                            nos[i]["mesh"] = m
        if usadas < 3:
            return None
        g.doc["nodes"], g.doc["scenes"][0]["nodes"] = _podar(nos, topo)
        for m in g.doc.get("materials", []):
            m["doubleSided"] = m.get("alphaMode") == "MASK"
        return g.bytes(), usadas, fora

    def _peca(self, g, r, comps, texturas, geos, prontas):
        filtro = self._ler(comps["MeshFilter"][0]) if "MeshFilter" in comps else r
        ptr = getattr(filtro, "m_Mesh", None)
        if not ptr or not ptr.m_PathID:
            return None, False
        lote = getattr(r, "m_StaticBatchInfo", None)
        faixa = (lote.firstSubMesh, lote.subMeshCount) if lote is not None and lote.subMeshCount else None
        k = self._id(ptr), tuple(self._id(m) for m in r.m_Materials), faixa
        if k not in prontas:
            mesh = self._ler(ptr)
            prontas[k] = None if mesh is None else self._malha(g, mesh, r.m_Materials, texturas, 0, geos, faixa)
        return prontas[k], bool(faixa) and not getattr(getattr(r, "m_StaticBatchRoot", None), "m_PathID", 0)

    def _terreno(self, g, r) -> int | None:
        d = self._ler(r.m_TerrainData)
        if d is None:
            return None
        h = d.m_Heightmap
        lado = getattr(h, "m_Resolution", None) or h.m_Width
        z = np.array(h.m_Heights, dtype="<f4").reshape(-1, lado)
        passo = max(1, (lado - 1) // TERRENO_LADO)
        z = z[::passo, ::passo] / 32766 * h.m_Scale.y
        a, l = z.shape
        gz, gx = np.mgrid[0:a, 0:l].astype("<f4") * passo
        v = np.stack([-gx * h.m_Scale.x, z, gz * h.m_Scale.z], 2).reshape(-1, 3).astype("<f4")
        dz, dx = np.gradient(z, passo * h.m_Scale.z, passo * h.m_Scale.x)
        n = np.stack([dx, np.ones_like(z), -dz], 2).reshape(-1, 3)
        n = (n / np.linalg.norm(n, axis=1, keepdims=True)).astype("<f4")
        i = (np.arange(a - 1)[:, None] * l + np.arange(l - 1)).reshape(-1)
        tri = np.stack([i, i + 1, i + l, i + 1, i + l + 1, i + l], 1).reshape(-1).astype("<u4")
        mat = g.novo("materials", {"name": "terreno", "pbrMetallicRoughness": {
            "baseColorFactor": [.23, .27, .16, 1], "metallicFactor": 0, "roughnessFactor": 1}})
        return g.novo("meshes", {"name": "terreno", "primitives": [{"attributes": {
            "POSITION": g.dados(v, True, target=34962), "NORMAL": g.dados(n, target=34962)},
            "indices": g.dados(tri, target=34963), "material": mat}]})

    def _malha(self, g: Glb, mesh, materiais, texturas, ossos=0, geos=None, faixa=None) -> int | None:
        """`geos` guarda a geometria já gravada; `faixa` usa só parte das submalhas (static batching)."""
        k = id(mesh)
        if geos is None or k not in geos:
            geo = self._geometria(g, mesh, ossos)
            if geos is not None:
                geos[k] = geo
        else:
            geo = geos[k]
        if geo is None:
            return None
        attr, indices = geo
        prims = []
        ini = faixa[0] if faixa else 0
        for s, idx in enumerate(indices[ini:ini + faixa[1]] if faixa else indices):
            if idx is None:
                continue
            p = {"attributes": attr, "indices": idx}
            mat = self._ler(materiais[min(s, len(materiais) - 1)]) if materiais else None
            if mat is not None:
                p["material"] = self._material(g, mat, texturas)
            prims.append(p)
        return g.novo("meshes", {"name": mesh.m_Name, "primitives": prims}) if prims else None

    def _geometria(self, g: Glb, mesh, ossos):
        from UnityPy.helpers.MeshHelper import MeshHandler
        h = MeshHandler(mesh)
        h.process()
        if not h.m_VertexCount or not h.m_Vertices:
            return None
        n = h.m_VertexCount

        def matriz(v, c):
            return np.nan_to_num(np.array(v, dtype="<f4").reshape(n, -1)[:, :c], posinf=0, neginf=0)

        attr = {"POSITION": g.dados(matriz(h.m_Vertices, 3) * np.array([-1, 1, 1], "<f4"), True, target=34962)}
        if h.m_Normals:
            nrm = matriz(h.m_Normals, 3) * np.array([-1, 1, 1], "<f4")
            tam = np.linalg.norm(nrm, axis=1, keepdims=True)
            nrm = np.where(tam > 1e-6, nrm / np.maximum(tam, 1e-6), np.array([0, 1, 0], "<f4"))
            attr["NORMAL"] = g.dados(nrm.astype("<f4"), target=34962)
        if h.m_UV0:
            uv = matriz(h.m_UV0, 2).copy()
            uv[:, 1] = 1 - uv[:, 1]
            attr["TEXCOORD_0"] = g.dados(uv, target=34962)
        if ossos and h.m_BoneIndices:
            j = np.array(h.m_BoneIndices, dtype=np.int64).reshape(n, -1)[:, :4]
            w = (np.array(h.m_BoneWeights, dtype="<f4").reshape(n, -1)[:, :4] if h.m_BoneWeights
                 else np.ones((n, 1), "<f4"))
            j = np.pad(j, ((0, 0), (0, 4 - j.shape[1])))
            w = np.pad(w, ((0, 0), (0, 4 - w.shape[1])))
            w[(j < 0) | (j >= ossos)] = 0
            soma = w.sum(1, keepdims=True)
            w = np.where(soma > 0, w / np.maximum(soma, 1e-8), np.array([1, 0, 0, 0], "<f4"))
            attr["JOINTS_0"] = g.dados(np.where(w > 0, j, 0).astype("<u2"), target=34962)
            attr["WEIGHTS_0"] = g.dados(w.astype("<f4"), target=34962)
        indices = []
        for tri in h.get_triangles():
            tri = np.array(tri, dtype=np.int64).reshape(-1, 3)
            tri = tri[(tri < n).all(1)][:, ::-1]
            if not len(tri):
                indices.append(None)
                continue
            idx = tri.astype("<u4" if n > 65535 else "<u2").reshape(-1)
            indices.append(g.dados(idx, target=34963))
        return attr, indices

    def _material(self, g: Glb, mat, cache) -> int:
        k = id(mat)
        if k in cache:
            return cache[k]

        def tabela(l):
            return {(a if isinstance(a, str) else a.name): b for a, b in l or []}
        p = mat.m_SavedProperties
        tex, num, cores = tabela(p.m_TexEnvs), tabela(p.m_Floats), tabela(p.m_Colors)
        com = {a: e for a, e in tex.items() if e.m_Texture.m_PathID}
        nome = next((a for a in _COR if a in com), None) or next((a for a in com if not _NAO_COR.search(a)), None)
        pbr = {"metallicFactor": 0, "roughnessFactor": 0.85}
        item = {"name": mat.m_Name, "pbrMetallicRoughness": pbr, "doubleSided": True}
        if (c := cores.get("_BaseColor") or cores.get("_Color")) is not None:
            pbr["baseColorFactor"] = [min(max(float(x), 0), 1) for x in (c.r, c.g, c.b)] + [1]
        t = self._ler(com[nome].m_Texture) if nome else None
        if t is not None and hasattr(t, "image") and t.m_Width and t.m_Height:
            chave_t = ("tex", id(t))
            recorte = (mat.m_CustomRenderQueue or 0) >= 2450 or num.get("_Mode", 0) >= 1 or num.get("_AlphaClip", 0) >= 1
            if (chave_t, recorte) not in cache:
                img = t.image
                recorte_real = recorte and "A" in img.getbands() and img.getchannel("A").getextrema()[0] < 250
                cache[chave_t, recorte] = g.imagem(img, recorte_real), recorte_real
            indice, alfa = cache[chave_t, recorte]
            info = {"index": indice}
            e, o = com[nome].m_Scale, com[nome].m_Offset
            if (e.x, e.y, o.x, o.y) != (1, 1, 0, 0):
                info["extensions"] = {"KHR_texture_transform": {"scale": [e.x, e.y], "offset": [o.x, 1 - o.y - e.y]}}
                g.doc["extensionsUsed"] = ["KHR_texture_transform"]
            pbr["baseColorTexture"] = info
            if alfa:
                item.update(alphaMode="MASK", alphaCutoff=0.4)
        cache[k] = g.novo("materials", item)
        return cache[k]

    def _uma(self, ptr_mesh, materiais):
        g = Glb()
        mesh = self._ler(ptr_mesh) if callable(getattr(ptr_mesh, "deref", None)) else ptr_mesh.read()
        if mesh is None or (m := self._malha(g, mesh, materiais, {})) is None:
            return None
        g.doc["nodes"] = [{"name": mesh.m_Name, "mesh": m}]
        g.doc["scenes"][0]["nodes"] = [0]
        return g.bytes(), 0

    def _estaticos(self, por_tipo):
        for o in por_tipo.get("MeshFilter", []):
            try:
                f = o.read()
                if not f.m_Mesh.m_PathID or (k := chave(f.m_Mesh)) in self.feitas:
                    continue
                self.feitas.add(k)
                go = self._ler(f.m_GameObject)
                r = next((self._ler(p) for p in self._componentes(go).get("MeshRenderer", [])), None)
                nome = self._ler(f.m_Mesh).m_Name or go.m_Name
            except (FileNotFoundError, KeyError, ValueError, AttributeError):
                continue  # malha embutida na engine ou em arquivo que não veio com o jogo
            if r := self._tentar(nome, lambda: self._uma(f.m_Mesh, r.m_Materials if r else [])):
                yield r

    def _soltas(self, por_tipo):
        for o in por_tipo.get("Mesh", []):
            if (k := chave(o)) not in self.feitas:
                self.feitas.add(k)
                nome = o.peek_name() or "Mesh"
                if r := self._tentar(nome, lambda: self._uma(o, [])):
                    yield r


def _podar(nos: list[dict], topo: list[int]) -> tuple[list[dict], list[int]]:
    """Tira os nós que não levam a nenhuma malha."""
    util = [("mesh" in n) for n in nos]
    ordem, pilha = [], list(topo)
    while pilha:
        i = pilha.pop()
        ordem.append(i)
        pilha += nos[i].get("children", [])
    for i in reversed(ordem):
        util[i] = util[i] or any(util[f] for f in nos[i].get("children", []))
    novo = {}
    for i in ordem:
        if util[i]:
            novo[i] = len(novo)
    saida = []
    for i in novo:
        n = dict(nos[i])
        if filhos := [novo[f] for f in n.pop("children", []) if util[f]]:
            n["children"] = filhos
        saida.append(n)
    return saida, [novo[i] for i in topo if util[i]]
