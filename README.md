# Raio-X de jogos

Site local que encontra os jogos instalados no PC, extrai os recursos e mostra tudo numa galeria:
texturas, áudio, vídeos, modelos 3D, animações, personagens, cenários montados e a lista de funções.

## Como usar

Requer Python 3.13 (testado no Windows 11).

```powershell
pip install -r requirements.txt
```

```powershell
python site_jogos.py
```

O site abre em http://127.0.0.1:5000 e só responde neste computador. As extrações ficam em `dados/`,
que não vai para o Git.

## Engines

| Engine | Texturas, áudio e vídeo | 3D | Funções |
|---|---|---|---|
| Unity | sim | modelos, animações, cenários e personagens | C# (Mono); IL2CPP não |
| Unreal 4 | sim | modelos, animações, cenários e personagens | Blueprints |
| Unreal 5 | sim | não | não |
| Godot | sim | arquivos originais | não |

A lista de funções traz nomes e parâmetros, não o código.

## Ferramentas externas (opcionais)

Não estão no repositório; baixe e coloque nestas pastas:

- `ferramentas/cue4parse/cue4parse.exe`: [CUE4Parse.CLI](https://github.com/joric/CUE4Parse.CLI), para o 3D da Unreal 4.
- `ferramentas/gdre/`: [gdsdecomp](https://github.com/GDRETools/gdsdecomp), para Godot.
- UnrealPak, da Unreal Engine instalada, para pacotes Oodle e IoStore.
- [REA](https://github.com/morluto/rea), usado via `npx`, para ZIP, ASAR e PCK.

`ferramentas/three/` contém o [three.js](https://threejs.org) (licença MIT).

## Arquivos

- `site_jogos.py`: biblioteca de jogos e fila de extração. `buscador.py`: procura os jogos no PC.
- `extrator.py`: extração. `unreal_pak.py`, `unreal_modelos.py`, `unity_modelos.py` e `godot.py`: cada engine.
- `cenas.py`: cenários e personagens. `funcoes.py`: classes e funções. `glb.py`: arquivos 3D.
- `viewer.py` e `visor3d.js`: galeria, visualizador 3D e mapa de textura.
- `economizar.py`: reduz o espaço de uma extração pronta.

## Direitos

Os recursos extraídos pertencem aos donos de cada jogo. Use só com jogos que você possui e não redistribua o conteúdo.
