"""unreal_modelos.py — modelos e animações 3D da Unreal 4, com o CUE4Parse.CLI (ferramentas/cue4parse).

O CUE4Parse.CLI (Apache-2.0, https://github.com/joric/CUE4Parse.CLI) devolve a malha em GLB sem
textura e a animação em PSA. Aqui a textura já extraída é embutida e o PSA vira GLB.
Jogos UE5 exigem um arquivo de mappings próprio de cada jogo e não são suportados.
"""
from __future__ import annotations

import json
import mmap
import re
import shutil
import struct
import subprocess
from collections import Counter, OrderedDict
from pathlib import Path

import numpy as np

from glb import Glb, ler_acessor, quaternios

CUE = Path(__file__).parent / "ferramentas" / "cue4parse" / "cue4parse.exe"
LOTE = 150
_RUIDO = re.compile(r"/(T|M|MI|MF|MPC|BP|WBP|ABP|LUT)_[^/]*$|_(PhysicsAsset|Skeleton)\.uasset$", re.I)
_COR = re.compile(r"base.?colou?r|albedo|diffuse|_(bc|d|b|c|col|dif|alb|color)(_|\d|$)|^(d|bc|color|texture|tex)$", re.I)
_NAO_COR = re.compile(r"norm|rough|metal|mask|(^|_)(msk|id|ref|alpha|depth|root)(_|\d|$)|_(n|nm|nrm|r|m|ao|orm|arm|rma|mrao|ord|e|h|s|o)(_|\d|$)|emis|height|occl"
                      r"|spec|opac|noise|detail|flow|sss|lut|curve", re.I)


_PARAM_COR = [re.compile(p, re.I) for p in (r"^(base|main|albedo|diffuse)[ _]?colou?r$", r"^colou?r( ?[a1])?$|(hair|root|tip)[ _]?colou?r",
                                             r"base ?colou?r|albedo|diffuse", r"^(emm?i?|emissive)[ _]?colou?r$")]


_P_COR = re.compile(r"^(tex_)?(dif|diffuse|albedo|base|base[ _]?colou?r|colou?r[ _]?map|tex_colou?r|skin ?texture)$", re.I)
_P_OUTRO = re.compile(r"^(emi|emissive|e_|em\d|orm|nrm|dnmap|drop|rt_|cum|sweat)|env$|dif(red|green|blue)", re.I)
_FINAL_COR = re.compile(r"_(bc|d|c|col|dif|alb|color|basecolor|albedo|diffuse)\d*(_[a-z]+)?$", re.I)
_GENERICA = re.compile(r"turbulence|blank_|^blank|default|fx_tile|^ui_\d|noise", re.I)
_USA_ALFA = re.compile(r"hair|lash|brow|decal|tags|lace|wing|leaf|leaves|foliage|grass|fur(_|$)|feather|flower", re.I)
_P_ALFA = re.compile(r"^(alpha|opacity|(alpha|opacity)[ _]?(mask|map|tex(ture)?))$", re.I)
_P_MASCARA = re.compile(r"^(tex_)?(msk|mask)$", re.I)
_P_RELEVO = re.compile(r"^(tex_)?(nrm|normal|n|normal[ _]?(map|tex(ture)?)|base[ _]?normal)$", re.I)
_P_TELA = re.compile(r"^screen(info)?$", re.I)
_SUFIXO = re.compile(r"_(bc|d|b|c|col|dif|alb|color|basecolor|albedo|diffuse|n|nm|nrm|normal)$", re.I)


def achar_cue() -> str | None:
    return str(CUE) if CUE.exists() else shutil.which("cue4parse")


def versao_ue(paks: Path) -> tuple[int, int] | None:
    """Versão da engine: carimbo do executável ou, sem ele, formato do .utoc."""
    raiz = paks.parents[1]  # <jogo>/Content/Paks -> <jogo>
    exes = sorted(raiz.rglob("*.exe"), key=lambda p: -p.stat().st_size)[:2]
    largo = "".join("%s\\x00" % re.escape(c) for c in "++UE").encode() + rb"[45]\x00\+\x00" \
        + b"".join(re.escape(c.encode()) + rb"\x00" for c in "Release-") + rb"(\d)\x00\.\x00(\d(?:\x00\d)?)"
    for e in exes:
        if not e.stat().st_size:
            continue
        with open(e, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as m:
            for padrao in (rb"\+\+UE[45]\+Release-(\d)\.(\d+)", largo):
                if x := re.search(padrao, m):
                    return int(x[1]), int(x[2].replace(b"\0", b""))
    for u in paks.glob("*.utoc"):
        with open(u, "rb") as f:
            if f.read(17)[16:] > b"\x03":
                return 5, 0
    return None


def _psa(dados: bytes) -> dict[str, tuple[int, int, bytes]]:
    r, i = {}, 0
    while i + 32 <= len(dados):
        nome = dados[i:i + 20].split(b"\0")[0].decode("ascii", "replace")
        _, tam, qtd = struct.unpack_from("<iii", dados, i + 20)
        r[nome] = tam, qtd, dados[i + 32:i + 32 + tam * qtd]
        i += 32 + tam * qtd
    return r


def _ossos_psa(psa) -> list[str]:
    tam, qtd, d = psa["BONENAMES"]
    return [d[k * tam:k * tam + 64].split(b"\0")[0].decode("utf-8", "replace") for k in range(qtd)]


class ModelosUnreal:
    def __init__(self, exe: str, paks: Path, chaves: list[bytes], tmp: Path, texturas: dict[str, Path],
                 detalhe=lambda m: None, verificar=lambda: None):
        v = versao_ue(paks) or (4, 27)
        if v[0] >= 5:
            raise RuntimeError("modelos 3D da UE5 exigem o arquivo de mappings (.usmap) do jogo; só a UE4 funciona")
        self.base = [exe, "-i", str(paks), "-g", f"GAME_UE4_{v[1]}"]
        for c in chaves:
            self.base += ["-k", "0x" + c.hex()]
        self.tmp, self.detalhe, self.verificar = tmp, detalhe, verificar
        self.texturas = {_pacote(k): v for k, v in texturas.items()}
        self.falhas: Counter = Counter()
        self.esqueletos: list[dict] = []  # malhas com esqueleto, para casar com as animações
        self._materiais: dict[str, list | None] = {}
        self._img: OrderedDict = OrderedDict()

    def _rodar(self, args: list[str], timeout=1800) -> str:
        p = subprocess.run(self.base + args, capture_output=True, encoding="utf-8", errors="replace",
                           timeout=timeout, cwd=self.tmp)
        return p.stdout

    def _lote(self, nomes: list[str], *extra: str) -> Path:
        self.verificar()
        saida = self.tmp / "cue"
        shutil.rmtree(saida, ignore_errors=True)
        saida.mkdir()
        (self.tmp / "lista.txt").write_text("\n".join(nomes), encoding="utf-8")
        self._rodar(["-c", "lista.txt", "-o", "cue", "-y", "--export-materials", "False",
                     "--export-morph-targets", "False", *extra])
        return saida

    def exportar(self, prontos: set[str]):
        """Gera (pacote, tipo, bytes, pacote do modelo ou None). `prontos`: pacotes já extraídos."""
        todos = [x for x in self._listar() if x.endswith(".uasset")]
        nomes = [x for x in todos if x[:-7].lower() not in prontos and not _RUIDO.search(x)]
        resto = []
        for i in range(0, len(nomes), LOTE):
            self.detalhe(f"modelos 3D: {i} de {len(nomes)}")
            grupo = nomes[i:i + LOTE]
            saida = self._lote(grupo, "--mesh-format", "Gltf2")
            arquivos = [p for p in saida.rglob("*") if p.is_file()]
            feitos = {p.relative_to(saida).with_suffix("").as_posix().lower() for p in arquivos}
            resto += [x for x in grupo if x[:-7].lower() not in feitos]
            glbs = [(p.relative_to(saida).with_suffix("").as_posix(), Glb.ler(p.read_bytes()))
                    for p in arquivos if p.suffix == ".glb"]
            self._materiais_de(glbs)
            for pacote, g in glbs:
                self.verificar()
                try:
                    yield pacote, "modelo", self._malha(pacote, g), None
                except (ValueError, KeyError, IndexError) as e:
                    self.falhas[f"malha: {e}"[:100]] += 1
        if self.esqueletos:
            yield from self._animacoes(resto)

    def _materiais_de(self, glbs) -> None:
        self._ler_materiais({a for p, g in glbs for m in g.doc.get("materials", [])
                             if (a := self._achar(m.get("name", ""), p))})

    def refazer(self, modelos: dict[str, Path]):
        """Gera (pacote, bytes) dos modelos já extraídos, com os materiais lidos de novo do jogo."""
        self._listar()
        nomes = list(modelos)
        for i in range(0, len(nomes), 40):
            self.detalhe(f"texturas dos modelos: {i} de {len(nomes)}")
            glbs = [(p, Glb.ler(modelos[p].read_bytes())) for p in nomes[i:i + 40]]
            self._materiais_de(glbs)
            for p, g in glbs:
                self.verificar()
                yield p, self._malha(p, g)

    def cenas(self, prontos: set[str], modelos: dict[str, Path]):
        """Gera ("cenario", pacote, bytes, nº de peças) e ("funcoes", pacote, [classes], 0)."""
        import cenas
        import funcoes
        todos = self._listar()
        mapas = [x for x in todos if x.endswith(".umap")]
        logica = [x for x in todos if x.endswith(".uasset") and x[:-7].lower() not in prontos
                  and not re.search(r"/(T|M|MI|MF|MPC|LUT)_[^/]*$|_(PhysicsAsset|Skeleton)\.uasset$", x, re.I)]

        def ler(nomes, rotulo):
            for i in range(0, len(nomes), LOTE):
                self.detalhe(f"{rotulo}: {i} de {len(nomes)}")
                saida = self._lote(nomes[i:i + LOTE], "-f", "json")
                for p in saida.rglob("*.json"):
                    self.verificar()
                    try:
                        yield p.relative_to(saida).as_posix()[:-5], json.loads(p.read_text(encoding="utf-8-sig"))
                    except ValueError:
                        self.falhas["arquivo de lógica ou mapa ilegível"] += 1
        blueprints = {}
        for pacote, ex in ler(logica, "funções"):
            if any(x.get("Type", "").endswith("GeneratedClass") for x in ex):
                blueprints[pacote.lower()] = ex
                if classes := funcoes.blueprint(pacote, ex):
                    yield "funcoes", pacote, classes, 0
        lidos = [(p, ex, list(cenas.Mapa(p, ex, blueprints).pecas())) for p, ex in ler(mapas, "cenários")]
        # materiais que o mapa troca em cada objeto: a troca é por posição, então é preciso a lista da malha
        trocadas = {malha for *_, ps in lidos for malha, _, _, t in ps if any(t) and malha in self.existe}
        posicoes = {}
        for p, ex in ler([self.existe[x] for x in sorted(trocadas)], "materiais dos cenários"):
            posicoes[p.lower()] = next((ns for x in ex if (ns := _posicoes(x))), [])
        self._ler_materiais({t for *_, ps in lidos for *_, ts in ps for t in ts if t})
        for pacote, ex, pecas in lidos:
            if classes := funcoes.blueprint(pacote, ex):
                yield "funcoes", pacote, classes, 0
            m = cenas.Montagem(lambda g, mat, prontas: self.material(g, mat, mat.rsplit("/", 1)[-1], prontas))
            for malha, matriz, nome, trocas in pecas:
                self.verificar()
                if malha not in modelos:
                    self.falhas["peça de cenário sem modelo extraído (forma básica da engine)"
                                if malha.startswith("engine/") else "peça de cenário sem modelo extraído"] += 1
                elif not m.por(modelos[malha], matriz, nome,
                                {n: t for n, t in zip(posicoes.get(malha, []), trocas) if t}):
                    self.falhas["peça de cenário além do limite de tamanho"] += 1
            if m.pecas >= cenas.PECAS_MIN:
                yield "cenario", pacote, m.g.bytes(), m.pecas

    # ---- malhas

    def _malha(self, pacote: str, velho: Glb) -> bytes:
        """Reescreve o GLB só com o que interessa e embute a textura de cor."""
        d, g = velho.doc, Glb()

        def copiar(i, **kw):
            return g.dados(ler_acessor(velho, i), **kw)
        mapa_attr: dict = {}
        texturas: dict = {}
        malhas = []
        for m in d.get("meshes", []):
            prims = []
            for p in m["primitives"]:
                attr = {}
                for a in ("POSITION", "NORMAL", "TEXCOORD_0", "JOINTS_0", "WEIGHTS_0"):
                    if (i := p["attributes"].get(a)) is not None:
                        if i not in mapa_attr:
                            mapa_attr[i] = copiar(i, limites=a == "POSITION", target=34962)
                        attr[a] = mapa_attr[i]
                nova = {"attributes": attr}
                if "indices" in p:
                    nova["indices"] = copiar(p["indices"], target=34963)
                if "material" in p:
                    nova["material"] = p["material"]
                prims.append(nova)
            malhas.append({"name": m.get("name", ""), "primitives": prims})
        g.doc.update(meshes=malhas, nodes=d["nodes"], scenes=d["scenes"], scene=d.get("scene", 0))
        if d.get("skins"):
            g.doc["skins"] = [{**s, "inverseBindMatrices": copiar(s["inverseBindMatrices"])} for s in d["skins"]]
            self.esqueletos.append({"pacote": pacote, "nos": d["nodes"], "cena": d["scenes"],
                                    "nomes": {n.get("name") for n in d["nodes"]}, "peso": len(velho.bin)})
        for m in d.get("materials", []):
            nome = m.get("name", "")
            g.novo("materials", self.material(g, self._achar(nome, pacote), nome, texturas))
        return g.bytes()

    # ---- materiais

    def _listar(self) -> list[str]:
        todos = [x for x in self._rodar(["-l"], 300).splitlines() if not x.startswith("Engine/")]
        self.existe = {x[:-7].lower(): x for x in todos if x.endswith(".uasset")}
        self.por_nome = {}
        for x in self.existe:
            self.por_nome.setdefault(x.rsplit("/", 1)[-1], []).append(x)
        return todos

    def _achar(self, nome: str, perto: str) -> str | None:
        """Material pelo nome; se houver vários, o da pasta mais próxima do modelo."""
        return max(self.por_nome.get(nome.lower(), []), key=lambda x: _comum(x, perto), default=None)

    def _ler_materiais(self, pacotes: set[str]) -> None:
        for _ in range(5):  # a instância herda do material pai
            faltam = [p for p in pacotes if p in self.existe and p not in self._materiais]
            if not faltam:
                return
            for p in faltam:
                self._materiais[p] = None
            pacotes = set()
            for i in range(0, len(faltam), LOTE):
                saida = self._lote([self.existe[p] for p in faltam[i:i + LOTE]], "-f", "json")
                for p in saida.rglob("*.json"):
                    try:
                        m = _ler_material(json.loads(p.read_text(encoding="utf-8-sig")))
                    except ValueError:
                        continue
                    self._materiais[p.relative_to(saida).as_posix()[:-5].lower()] = m
                    if m["pai"]:
                        pacotes.add(m["pai"])

    def _aparencia(self, pacote: str | None) -> dict:
        """Texturas e cor do material. Ordem da cor: textura de cor definida pelo material, cor definida por ele
        e, por último, as texturas citadas sem parâmetro, que podem ser só exemplo."""
        niveis, p = [], pacote
        while p and len(niveis) < 5 and (m := self._materiais.get(p)):
            niveis.append(m)
            p = m["pai"]
        r = {"cor": None, "fator": None, "alfa": None, "relevo": None, "tela": None, "luz": False, "olho": None,
             "nome": (pacote or "").rsplit("/", 1)[-1],
             "modo": next((m["modo"] for m in niveis if m["modo"]), "BLEND_Opaque"),
             "decalque": bool(re.search(r"decal|tags", " ".join([pacote or "", *(m["pai"] or "" for m in niveis)])))}

        def parametro(padrao):
            return next((c for m in niveis for n, c in m["texturas"] if c in self.texturas and padrao.search(n)), None)
        definidas, citadas = [], []
        cor, forte = next((m["cor"] for m in niveis if m["cor"]), (None, False))
        for k, m in enumerate(niveis):
            for par, cam in m["texturas"]:
                curto = cam.rsplit("/", 1)[-1]
                if cam not in self.texturas or _P_TELA.search(par) or _GENERICA.search(curto):
                    continue
                if _P_COR.search(par):
                    definidas.append((5, -k, cam))
                elif (_FINAL_COR.search(curto) or not _NAO_COR.search(curto)) and not _NAO_COR.search(par) \
                        and not _P_OUTRO.search(par):
                    nota = 2 * bool(_COR.search(curto)) + bool(_COR.search(par))
                    (definidas if par else citadas).append((nota, -k, cam))

        def melhor(lista, minimo):
            boas = [x for x in lista if x[0] >= minimo]
            return max(boas, key=lambda x: (x[1], x[0])) if boas else None
        t = melhor(definidas, 1) or (None if cor and forte else melhor(citadas, 2))
        tela = parametro(_P_TELA)
        if t is None and cor is None and not tela:
            t = melhor(definidas, 0) or melhor(citadas, 0)
        iris, branco = (parametro(re.compile(p, re.I)) for p in (r"^iris ?colou?r$", r"^sclera ?colou?r$"))
        if iris and branco:
            r["olho"], t = (self.texturas[iris], self.texturas[branco]), (0, 0, branco)
        r["cor"], r["fator"] = t and self.texturas[t[2]], None if t else cor
        if tela and not t:
            r["tela"] = self.texturas[tela], next((m["tela"] for m in niveis if m["tela"]), None)
        alfa = parametro(_P_ALFA) or (parametro(_P_MASCARA) if r["decalque"] else None)
        r["alfa"] = alfa and self.texturas[alfa]
        relevo = parametro(_P_RELEVO)
        if not relevo and t:  # sem parâmetro, só vale o par da textura de cor: T_X_BaseColor e T_X_N
            base = _SUFIXO.sub("", t[2])
            relevo = next((c for m in niveis for _, c in m["texturas"] if c in self.texturas
                           and re.search(r"_(n|nm|nrm|normal)$", c) and _SUFIXO.sub("", c) == base), None)
        r["relevo"] = relevo and self.texturas[relevo]
        r["luz"] = not t and any(re.search(r"emm?is", m["pai"] or "") for m in niveis)
        return r

    def material(self, g: Glb, pacote: str | None, nome: str, prontas: dict) -> dict:
        """Material glTF. `prontas`: texturas que o arquivo `g` já tem."""
        a = self._aparencia(pacote)
        pbr = {"metallicFactor": 0, "roughnessFactor": 0.85}
        m = {"name": nome, "pbrMetallicRoughness": pbr, "doubleSided": True}

        def textura(chave, fazer, alfa=False):
            if chave not in prontas:
                prontas[chave] = g.imagem(fazer(), alfa)
            return {"index": prontas[chave]}
        if a["fator"]:
            pbr["baseColorFactor"] = list(a["fator"])
        recorte = None
        # "Masked" sozinho não basta: em corpo e rosto o alfa da textura de cor guarda outra coisa
        if a["modo"] != "BLEND_Opaque" and (a["alfa"] or a["modo"] != "BLEND_Masked" or _USA_ALFA.search(a["nome"])):
            recorte = self._recorte(a)
        if recorte is not None:
            pbr["baseColorTexture"] = textura((a["cor"], a["alfa"]), lambda: self._com_alfa(a["cor"], recorte), True)
            if a["modo"] in ("BLEND_Masked", "BLEND_Opaque") or a["alfa"] and not a["decalque"]:
                m.update(alphaMode="MASK", alphaCutoff=0.33)
            else:
                m["alphaMode"] = "BLEND"
        else:
            if a["olho"]:
                pbr["baseColorTexture"] = textura(a["olho"], lambda: self._olho(*a["olho"]))
            elif a["cor"]:
                pbr["baseColorTexture"] = textura(a["cor"], lambda: self._abrir(a["cor"]).convert("RGB"))
            if a["modo"] not in ("BLEND_Opaque", "BLEND_Masked") and not a["tela"] and (
                    not a["cor"] or re.search(r"glass|visor|lens|_op$", f"{a['nome']} {a['cor'].stem}", re.I)):
                # vidro e brilho: translúcido; sem cor nem textura (lágrima, sombra do olho): quase invisível
                m["alphaMode"] = "BLEND"
                pbr["baseColorFactor"] = [*(a["fator"] or [1, 1, 1])[:3], 0.35 if a["fator"] or a["cor"] else 0.03]
        if a["relevo"]:
            m["normalTexture"] = textura(("relevo", a["relevo"]), lambda: self._relevo(a["relevo"]))
        if a["tela"]:
            arq, cor = a["tela"]
            pbr["baseColorFactor"] = [0, 0, 0, 1]
            m["emissiveTexture"] = textura(arq, lambda: self._abrir(arq).convert("RGB"))
            m["emissiveFactor"] = list((cor or [1, 1, 1])[:3])
        elif a["luz"]:
            m["emissiveFactor"] = list((a["fator"] or [1, 1, 1])[:3])
        return m

    def _abrir(self, arq: Path):
        from PIL import Image
        if arq not in self._img:
            img = Image.open(arq)
            img = img.convert("RGBA" if "A" in img.getbands() else "RGB")
            img.thumbnail((1024, 1024))
            self._img[arq] = img
            if len(self._img) > 48:
                self._img.popitem(last=False)
        return self._img[arq]

    def _recorte(self, a: dict):
        """Canal de transparência, ou None se não houver um que faça sentido."""
        from PIL import ImageChops
        for arq, canais in ((a["alfa"], "RA"), (a["cor"], "A")):
            for c in canais if arq else "":
                img = self._abrir(arq)
                if c not in img.getbands():
                    continue
                canal = img.getchannel(c)
                h = canal.histogram()
                visivel = sum(h[85:]) / sum(h)
                if 0.02 < visivel < 0.995:
                    return canal
        if a["cor"] and a["decalque"]:  # adesivo de fundo preto, somado à superfície pelo jogo
            r, g, b = self._abrir(a["cor"]).convert("RGB").split()
            return ImageChops.lighter(ImageChops.lighter(r, g), b)
        return None

    def _olho(self, iris: Path, branco: Path):
        """A Unreal desenha a íris reduzida no centro da esclera."""
        from PIL import Image, ImageDraw, ImageFilter
        fundo = self._abrir(branco).convert("RGB").resize((512, 512))
        lado = 164
        mascara = Image.new("L", (lado, lado), 0)
        ImageDraw.Draw(mascara).ellipse((5, 5, lado - 6, lado - 6), fill=255)
        fundo.paste(self._abrir(iris).convert("RGB").resize((lado, lado)), ((512 - lado) // 2,) * 2,
                    mascara.filter(ImageFilter.GaussianBlur(2)))
        return fundo

    def _com_alfa(self, cor: Path | None, canal):
        from PIL import Image
        img = self._abrir(cor).convert("RGB") if cor else Image.new("RGB", canal.size, (255, 255, 255))
        if img.size != canal.size:
            canal = canal.resize(img.size)
        img.putalpha(canal)
        return img

    def _relevo(self, arq: Path):
        from PIL import Image, ImageOps
        img = self._abrir(arq).convert("RGB").resize((512, 512))
        r, g, b = img.split()
        return Image.merge("RGB", (r, ImageOps.invert(g), b))  # a Unreal usa o verde invertido em relação ao glTF

    # ---- animações

    def _animacoes(self, nomes: list[str]):
        for i in range(0, len(nomes), LOTE):
            self.detalhe(f"animações 3D: {i} de {len(nomes)}")
            saida = self._lote(nomes[i:i + LOTE], "--mesh-format", "ActorX")
            for p in saida.rglob("*.psa"):
                self.verificar()
                pacote = p.relative_to(saida).with_suffix("").as_posix()
                try:
                    r = self._animacao(pacote, _psa(p.read_bytes()))
                    if r:
                        yield pacote, "animacao", *r
                    else:
                        self.falhas["animação sem modelo com o mesmo esqueleto"] += 1
                except (ValueError, KeyError, struct.error) as e:
                    self.falhas[f"animação: {e}"[:100]] += 1

    def _animacao(self, pacote: str, psa) -> tuple[bytes, str] | None:
        ossos = _ossos_psa(psa)
        conj = set(ossos)

        def nota(e):
            comum = len(conj & e["nomes"])
            a, b = pacote.lower().split("/"), e["pacote"].lower().split("/")
            perto = next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
            return comum >= 0.6 * len(e["nomes"]) and comum, perto, e["peso"]
        melhor = max(self.esqueletos, key=nota)
        if len(conj & melhor["nomes"]) < max(1, 0.6 * len(conj)):
            return None
        info = psa["ANIMINFO"][2]
        fps = struct.unpack_from("<f", info, 152)[0] or 30.0
        chaves = np.frombuffer(psa["ANIMKEYS"][2], "<f4").reshape(-1, len(ossos), 8)
        escalas = (np.frombuffer(psa["SCALEKEYS"][2], "<f4").reshape(-1, len(ossos), 4)
                   if psa.get("SCALEKEYS", (0, 0))[1] == psa["ANIMKEYS"][1] else None)
        g = Glb()
        nos = [{k: v for k, v in n.items() if k not in ("mesh", "skin")} for n in melhor["nos"]]
        g.doc.update(nodes=nos, scenes=melhor["cena"])
        indice = {}
        for i, n in enumerate(nos):
            indice.setdefault(n.get("name"), i)
        canais = []
        for k, osso in enumerate(ossos):
            if (no := indice.get(osso)) is None:
                continue
            c = chaves[:, k].astype(np.float64)
            canais.append((no, "translation", c[:, [0, 2, 1]] * [.01, .01, -.01]))
            # No PSA a raiz vem com a rotação conjugada em relação aos demais ossos.
            canais.append((no, "rotation", quaternios(c[:, [3, 5, 4, 6]] * [-1, -1, 1, 1 if k else -1])))
            if escalas is not None and np.abs(escalas[:, k, :3] - 1).max() > 1e-3:
                canais.append((no, "scale", escalas[:, k][:, [0, 2, 1]]))
        g.animacao(pacote.rsplit("/", 1)[-1], np.arange(len(chaves)) / fps, canais)
        return g.bytes(), melhor["pacote"]


def _pacote(caminho: str) -> str:
    """Forma única: "Jogo/Content/X" e "/Game/X" viram "game/x"; conteúdo de plugin vira "plugin/x"."""
    c = caminho.replace("../", "").strip("/").lower()
    pasta, _, nome = c.rpartition("/")
    antes, sep, depois = f"{pasta}/{nome.split('.')[0]}".partition("/content/")
    if not sep:
        return antes
    return f"{antes.rsplit('/', 1)[-1] if '/plugins/' in antes else 'game'}/{depois}"


def _posicoes(x: dict) -> list[str]:
    """Nomes dos materiais de uma malha, na ordem das posições."""
    p = x.get("Properties") or {}
    lista = next((v for k in ("StaticMaterials", "SkeletalMaterials", "Materials")
                  for v in (p.get(k), x.get(k)) if isinstance(v, list) and v), [])
    return [(_caminho(m.get("MaterialInterface") or m.get("Material")) or "").rsplit("/", 1)[-1]
            if isinstance(m, dict) else "" for m in lista]


def _comum(a: str, b: str) -> int:
    n = 0
    for x, y in zip(a.lower().split("/"), b.lower().split("/")):
        if x != y:
            break
        n += 1
    return n


def _caminho(ref) -> str | None:
    """{"ObjectPath": "Jogo/Content/X/M_Y.0"} -> "jogo/content/x/m_y"."""
    cam = ref.get("ObjectPath") if isinstance(ref, dict) else None
    return cam.rpartition(".")[0].lower() or None if isinstance(cam, str) else None


def _ler_material(exportados) -> dict:
    """texturas: [(parâmetro, pacote)]; pai: caminho; cor: (RGBA, se é a cor-base); modo: BlendMode ou None."""
    r = {"texturas": [], "pai": None, "cor": None, "modo": None, "tela": None}

    def andar(x, parametro=""):
        if isinstance(x, dict):
            info = x.get("ParameterInfo")
            if isinstance(info, dict):
                parametro = str(info.get("Name", ""))
            if isinstance(cam := x.get("ObjectPath"), str):
                r["texturas"].append((parametro, _pacote(cam)))
            for v in x.values():
                andar(v, parametro)
        elif isinstance(x, list):
            for v in x:
                andar(v, parametro)
    andar(exportados)
    for e in exportados if isinstance(exportados, list) else [exportados]:
        if not isinstance(e, dict) or "Material" not in e.get("Type", ""):
            continue
        p = e.get("Properties") or {}
        r["pai"] = r["pai"] or _caminho(p.get("Parent"))
        troca = p.get("BasePropertyOverrides") or {}
        r["modo"] = (r["modo"] or p.get("BlendMode") or troca.get("BlendMode")
                     or ("BLEND_Opaque" if troca.get("bOverride_BlendMode") else None))
        cores = {}
        for v in p.get("VectorParameterValues") or []:
            c, info = v.get("ParameterValue"), v.get("ParameterInfo")
            if isinstance(c, dict) and isinstance(info, dict):
                cores[str(info.get("Name", ""))] = [min(max(float(c.get(k, 0)), 0), 1) for k in "RGB"] + [1]
        r["tela"] = r["tela"] or cores.get("TexColor")
        for i, padrao in enumerate(_PARAM_COR):
            if r["cor"] is None and (c := next((c for n, c in cores.items() if padrao.search(n)), None)):
                r["cor"] = c, i == 0
    return r
