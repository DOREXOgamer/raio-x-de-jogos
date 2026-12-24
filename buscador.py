"""buscador.py — encontra jogos instalados no Windows e identifica a engine de cada um."""
from __future__ import annotations

import json
import os
import re
import ctypes
from pathlib import Path

from godot import pck_embutido

try:
    import winreg
except ImportError:  # fora do Windows só a adição manual funciona
    winreg = None

# Itens da Steam que não são jogos.
NAO_JOGOS = re.compile(r"^(Steamworks|Proton|Steam Linux Runtime|Godot Engine|Blender$)", re.I)
PASTAS_COMUNS = ("Games", "Jogos", "XboxGames", "GOG Games", "Epic Games")

# engine -> (nível, explicação mostrada no site)
SUPORTE = {
    "Unity":       ("bom", "Texturas, sprites, áudio, modelos, animações e textos"),
    "Godot":       ("bom", "Projeto recuperado: texturas, áudio, cenas e scripts"),
    "Electron":    ("bom", "Pacotes ASAR, via REA"),
    "RPG Maker":   ("parcial", "Só arquivos soltos sem criptografia"),
    "Ren'Py":      ("parcial", "Só arquivos soltos; .rpa não é aberto"),
    "Unreal":      ("parcial", "Texturas e sons; modelos 3D e animações só na UE4"),
    "Source":      ("parcial", "Só arquivos soltos; .vpk não é aberto"),
    "GameMaker":   ("parcial", "Imagens e áudio achados dentro do data.win"),
    "Outra":       ("parcial", "Arquivos soltos, ZIPs e mídia embutida"),
}


def _valor_registro(raiz, chave: str, nome: str) -> str | None:
    try:
        with winreg.OpenKey(raiz, chave) as k:
            return winreg.QueryValueEx(k, nome)[0]
    except OSError:
        return None


def _campos_vdf(texto: str, campo: str) -> list[str]:
    return [v.replace("\\\\", "\\") for v in re.findall(rf'"{campo}"\s+"([^"]*)"', texto, re.I)]


def _discos_locais() -> set[str]:
    """Letras de discos físicos. Rede e nuvem montada (rclone, Google Drive) ficam
    de fora: listar pastas ali pode levar minutos."""
    if not winreg:
        return set()
    k32 = ctypes.windll.kernel32
    letras = set()
    for i in range(26):
        if not k32.GetLogicalDrives() >> i & 1:
            continue
        letra = chr(65 + i)
        fs = ctypes.create_unicode_buffer(64)
        if (k32.GetDriveTypeW(f"{letra}:\\") in (2, 3)  # removível, fixo
                and k32.GetVolumeInformationW(f"{letra}:\\", None, 0, None, None, None, fs, 64)
                and fs.value.upper() in ("NTFS", "REFS", "EXFAT", "FAT32")):
            letras.add(letra)
    return letras


def _steam():
    base = winreg and _valor_registro(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath")
    if not base:
        return
    libs = Path(base) / "steamapps" / "libraryfolders.vdf"
    if not libs.exists():
        return
    locais = _discos_locais()
    for lib in _campos_vdf(libs.read_text("utf-8", "replace"), "path"):
        if lib[:1].upper() not in locais:
            continue
        for acf in Path(lib, "steamapps").glob("appmanifest_*.acf"):
            t = acf.read_text("utf-8", "replace")
            nome, pasta = _campos_vdf(t, "name"), _campos_vdf(t, "installdir")
            tam = _campos_vdf(t, "SizeOnDisk")
            if nome and pasta and not NAO_JOGOS.match(nome[0]):
                yield nome[0], Path(lib, "steamapps", "common", pasta[0]), "Steam", int(tam[0]) if tam else None


def _epic():
    pasta = Path(os.environ.get("PROGRAMDATA", "C:/ProgramData"), "Epic/EpicGamesLauncher/Data/Manifests")
    for item in pasta.glob("*.item"):
        try:
            j = json.loads(item.read_text("utf-8"))
        except (OSError, ValueError):
            continue
        if "games" in j.get("AppCategories", []) and j.get("InstallLocation"):
            yield j.get("DisplayName", item.stem), Path(j["InstallLocation"]), "Epic", j.get("InstallSize")


def _gog():
    if not winreg:
        return
    chave = r"SOFTWARE\WOW6432Node\GOG.com\Games"
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, chave) as k:
            ids = [winreg.EnumKey(k, i) for i in range(winreg.QueryInfoKey(k)[0])]
    except OSError:
        return
    for i in ids:
        nome = _valor_registro(winreg.HKEY_LOCAL_MACHINE, f"{chave}\\{i}", "gameName")
        path = _valor_registro(winreg.HKEY_LOCAL_MACHINE, f"{chave}\\{i}", "path")
        if nome and path:
            yield nome, Path(path), "GOG", None


def _pastas_comuns():
    for letra in sorted(_discos_locais()):
        for nome in PASTAS_COMUNS:
            try:
                filhos = [p for p in Path(f"{letra}:/", nome).iterdir() if p.is_dir()]
            except OSError:
                continue
            for p in filhos:
                if detectar_engine(p) != "Outra":  # sem engine reconhecida não dá para afirmar que é jogo
                    yield p.name, p, "Pasta", None


def buscar() -> list[dict]:
    vistos: dict[str, dict] = {}
    for fonte in (_steam, _epic, _gog, _pastas_comuns):
        for nome, caminho, origem, tamanho in fonte():
            chave = os.path.normcase(str(caminho))
            if chave not in vistos and caminho.is_dir():
                vistos[chave] = descrever(caminho, nome, origem, tamanho)
    return list(vistos.values())


def descrever(caminho: Path, nome: str | None = None, origem="Manual", tamanho: int | None = None) -> dict:
    if tamanho is None and caminho.is_file():
        tamanho = caminho.stat().st_size
    return {"nome": nome or (caminho.stem if caminho.is_file() else caminho.name),
            "caminho": str(caminho), "origem": origem, "tamanho": tamanho,
            "engine": detectar_engine(caminho)}


def _listar(pasta: Path, niveis: int, limite: list[int]):
    try:
        itens = list(os.scandir(pasta))
    except OSError:
        return
    for e in itens:
        limite[0] -= 1
        if limite[0] < 0:
            return
        yield e
    if niveis > 1:
        for e in itens:
            if e.is_dir(follow_symlinks=False):
                yield from _listar(Path(e.path), niveis - 1, limite)


def detectar_engine(caminho: Path) -> str:
    """Olha só nomes de arquivo nos primeiros níveis; não varre o jogo inteiro."""
    if caminho.is_file():
        nomes = {caminho.name.lower()}
    else:
        nomes = {e.name.lower() for e in _listar(caminho, 4, [6000])}
    ext = {os.path.splitext(n)[1] for n in nomes}
    if nomes & {"unityplayer.dll", "globalgamemanagers", "data.unity3d"} or ext & {".unity3d", ".assets"}:
        return "Unity"
    if nomes & {"paks", "windowsnoeditor"} or ".utoc" in ext or any(re.search(r"-windows(noeditor|client)?\.pak$", n) for n in nomes):
        return "Unreal"
    if ".pck" in ext:
        return "Godot"
    if "data.win" in nomes:
        return "GameMaker"
    if nomes & {"rpg_core.js", "rmmz_core.js"} or ext & {".rgssad", ".rgss2a", ".rgss3a"}:
        return "RPG Maker"
    if "renpy" in nomes or ".rpa" in ext:
        return "Ren'Py"
    if ".vpk" in ext:
        return "Source"
    if ".asar" in ext:
        return "Electron"
    try:  # jogo Godot de um arquivo só: PCK dentro do .exe
        exes = [caminho] if caminho.is_file() else list(caminho.glob("*.exe"))
        if any(e.suffix.lower() == ".exe" and pck_embutido(e) for e in exes):
            return "Godot"
    except OSError:
        pass
    return "Outra"
