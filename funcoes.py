"""funcoes.py — classes e funções do jogo: Blueprints da Unreal (JSON do CUE4Parse) e C# da Unity (.dll).

Só as assinaturas; o corpo das funções não é descompilado.
"""
from __future__ import annotations

import struct
from pathlib import Path

# ------------------------------------------------------------ Blueprints

_TIPOS_UE = {"IntProperty": "int", "Int64Property": "int64", "FloatProperty": "float", "DoubleProperty": "double",
             "BoolProperty": "bool", "ByteProperty": "byte", "NameProperty": "Name", "StrProperty": "String",
             "TextProperty": "Text"}


def _ref(d) -> str:
    n = d.get("ObjectName", "") if isinstance(d, dict) else ""
    n = n.split("'")[1] if "'" in n else n
    return n.rsplit(".", 1)[-1].rsplit(":", 1)[-1]


def _tipo_ue(p: dict) -> str:
    t = p.get("Type", "")
    if t == "ArrayProperty":
        return f"{_tipo_ue(p.get('Inner') or {})}[]"
    if t == "SetProperty":
        return f"Set<{_tipo_ue(p.get('ElementProp') or {})}>"
    if t == "MapProperty":
        return f"Map<{_tipo_ue(p.get('KeyProp') or {})}, {_tipo_ue(p.get('ValueProp') or {})}>"
    for k in ("PropertyClass", "Struct", "Enum", "InterfaceClass", "MetaClass"):
        if nome := _ref(p.get(k)):
            return nome
    return _TIPOS_UE.get(t) or t.replace("Property", "") or "?"


def blueprint(pacote: str, exportados: list) -> list[dict]:
    """Uma entrada por classe Blueprint do pacote."""
    r = []
    for i, c in enumerate(exportados):
        if not c.get("Type", "").endswith("GeneratedClass"):
            continue
        funcoes = []
        for f in exportados:
            if f.get("Type") != "Function" or f["Name"].startswith("ExecuteUbergraph") \
                    or _ref(f.get("Outer")) not in ("", c["Name"]):
                continue
            entra, sai = [], []
            for p in f.get("ChildProperties") or []:
                marcas = p.get("PropertyFlags", "")
                if "Parm" in marcas:
                    texto = f"{_tipo_ue(p)} {p['Name']}"
                    (sai if "OutParm" in marcas and "ReferenceParm" not in marcas else entra).append(texto)
            funcoes.append(f"{f['Name']}({', '.join(entra)})" + (f" → {', '.join(sai)}" if sai else ""))
        variaveis = [f"{_tipo_ue(p)} {p['Name']}" for p in c.get("ChildProperties") or [] if p.get("Name") != "UberGraphFrame"]
        if funcoes or variaveis:
            r.append({"classe": c["Name"].removesuffix("_C"), "base": _ref(c.get("SuperStruct") or c.get("Super")),
                      "pasta": pacote.rpartition("/")[0], "funcoes": funcoes, "variaveis": variaveis})
    return r


# ------------------------------------------------------------ C# (metadados ECMA-335)

_ELEM = {1: "void", 2: "bool", 3: "char", 4: "sbyte", 5: "byte", 6: "short", 7: "ushort", 8: "int", 9: "uint",
         10: "long", 11: "ulong", 12: "float", 13: "double", 14: "string", 22: "TypedReference", 24: "IntPtr",
         25: "UIntPtr", 28: "object"}


class _Net:
    def __init__(self, d: bytes):
        self.d = d
        pe = struct.unpack_from("<I", d, 0x3C)[0]
        if d[pe:pe + 4] != b"PE\0\0":
            raise ValueError("não é um executável")
        n_sec, opt = struct.unpack_from("<H", d, pe + 6)[0], struct.unpack_from("<H", d, pe + 20)[0]
        o = pe + 24
        dirs = o + (112 if struct.unpack_from("<H", d, o)[0] == 0x20B else 96)
        self.sec = [struct.unpack_from("<IIII", d, o + opt + 40 * i + 8) for i in range(n_sec)]
        cli = struct.unpack_from("<I", d, dirs + 14 * 8)[0]
        if not cli:
            raise ValueError("a DLL não é .NET")
        meta = self._pos(struct.unpack_from("<I", d, self._pos(cli) + 8)[0])
        if d[meta:meta + 4] != b"BSJB":
            raise ValueError("metadados .NET protegidos")
        p = meta + 16 + struct.unpack_from("<I", d, meta + 12)[0]
        fluxos = {}
        n = struct.unpack_from("<H", d, p + 2)[0]
        p += 4
        for _ in range(n):
            ini, tam = struct.unpack_from("<II", d, p)
            fim = d.index(b"\0", p + 8)
            fluxos[d[p + 8:fim].decode()] = meta + ini
            p += 8 + ((fim - p - 8) // 4 + 1) * 4
        self.strings, self.blobs = fluxos["#Strings"], fluxos.get("#Blob", 0)
        self._tabelas(fluxos.get("#~") or fluxos["#-"])

    def _pos(self, rva: int) -> int:
        for vtam, va, tam, bruto in self.sec:
            if va <= rva < va + max(vtam, tam):
                return rva - va + bruto
        raise ValueError("endereço fora do arquivo")

    def _tabelas(self, p: int) -> None:
        largo, validas = self.d[p + 6], struct.unpack_from("<Q", self.d, p + 8)[0]
        p += 24
        linhas = [0] * 64
        for t in range(64):
            if validas >> t & 1:
                linhas[t] = struct.unpack_from("<I", self.d, p)[0]
                p += 4
        s, g, b = (4 if largo & m else 2 for m in (1, 2, 4))

        def idx(t):
            return 4 if linhas[t] > 0xFFFF else 2

        def cod(bits, *ts):
            return 4 if max(linhas[t] for t in ts) >= 1 << (16 - bits) else 2
        campos = {0: (2, s, g, g, g), 1: (cod(2, 0, 0x1A, 0x23, 1), s, s),
                  2: (4, s, s, cod(2, 2, 1, 0x1B), idx(4), idx(6)), 3: (idx(4),), 4: (2, s, b), 5: (idx(6),),
                  6: (4, 2, 2, s, b, idx(8)), 7: (idx(8),), 8: (2, 2, s)}
        self.t: dict[int, list[tuple]] = {}
        for t, larguras in campos.items():
            f = struct.Struct("<" + "".join("H" if x == 2 else "I" for x in larguras))
            self.t[t] = list(f.iter_unpack(self.d[p:p + f.size * linhas[t]]))
            p += f.size * linhas[t]

    def texto(self, i: int) -> str:
        p = self.strings + i
        return self.d[p:self.d.index(b"\0", p)].decode("utf-8", "replace")

    def _num(self, p: int) -> tuple[int, int]:
        b = self.d[p]
        if b < 0x80:
            return b, p + 1
        if b < 0xC0:
            return (b & 0x3F) << 8 | self.d[p + 1], p + 2
        return (b & 0x1F) << 24 | int.from_bytes(self.d[p + 1:p + 4], "big"), p + 4

    def tipo_ref(self, cod: int) -> str:
        t, i = cod & 3, (cod >> 2) - 1
        if t > 1 or i < 0 or i >= len(self.t[2 - t]):
            return "?" if t < 2 else "genérico"
        return self.texto(self.t[2 - t][i][1]).split("`")[0]

    def _tipo(self, p: int) -> tuple[str, int]:
        e = self.d[p]
        p += 1
        if e in _ELEM:
            return _ELEM[e], p
        if e in (0x0F, 0x10, 0x1D, 0x45):  # ponteiro, ref, vetor, pinned
            t, p = self._tipo(p)
            return {0x0F: t + "*", 0x10: "ref " + t, 0x1D: t + "[]"}.get(e, t), p
        if e in (0x11, 0x12):
            c, p = self._num(p)
            return self.tipo_ref(c), p
        if e in (0x13, 0x1E):
            n, p = self._num(p)
            return f"T{n or ''}", p
        if e == 0x14:
            t, p = self._tipo(p)
            r, p = self._num(p)
            for _ in range(2):
                n, p = self._num(p)
                for _ in range(n):
                    _, p = self._num(p)
            return t + "[" + "," * (r - 1) + "]", p
        if e == 0x15:
            t, p = self._tipo(p)
            n, p = self._num(p)
            args = []
            for _ in range(n):
                a, p = self._tipo(p)
                args.append(a)
            return f"{t}<{', '.join(args)}>", p
        if e in (0x1F, 0x20):  # modificadores
            _, p = self._num(p)
            return self._tipo(p)
        raise ValueError(f"assinatura {e:#x}")

    def assinatura(self, blob: int) -> tuple[str, list[str]]:
        _, p = self._num(self.blobs + blob)
        conv = self.d[p]
        p += 1
        if conv & 0x10:
            _, p = self._num(p)
        n, p = self._num(p)
        ret, p = self._tipo(p)
        args = []
        for _ in range(n):
            a, p = self._tipo(p)
            args.append(a)
        return ret, args

    def campo(self, blob: int) -> str:
        _, p = self._num(self.blobs + blob)
        return self._tipo(p + 1)[0]


def _segura(fn, padrao):
    try:
        return fn()
    except (ValueError, IndexError, RecursionError):
        return padrao


def dll(arq: Path) -> list[dict]:
    """Classes de uma DLL .NET, sem o que o compilador gerou."""
    n = _Net(arq.read_bytes())
    tipos, campos, metodos, params = n.t[2], n.t[4], n.t[6], n.t[8]
    r = []
    for i, (_, nome, espaco, base, c0, m0) in enumerate(tipos):
        c1, m1 = (tipos[i + 1][4], tipos[i + 1][5]) if i + 1 < len(tipos) else (len(campos) + 1, len(metodos) + 1)
        classe = n.texto(nome)
        if "<" in classe or classe.startswith("$"):
            continue
        funcoes = []
        for k in range(m0 - 1, min(m1 - 1, len(metodos))):
            _, _, marcas, mn, sig, p0 = metodos[k]
            mnome = n.texto(mn)
            if marcas & 0x800 or "<" in mnome:  # construtores, propriedades e código do compilador
                continue
            p1 = metodos[k + 1][5] if k + 1 < len(metodos) else len(params) + 1
            ret, args = _segura(lambda: n.assinatura(sig), ("?", []))
            nomes = {params[q][1]: n.texto(params[q][2]) for q in range(p0 - 1, min(p1 - 1, len(params)))}
            args = [f"{a} {nomes.get(q, '')}".strip() for q, a in enumerate(args, 1)]
            funcoes.append(f"{'static ' if marcas & 0x10 else ''}{ret} {mnome}({', '.join(args)})")
        variaveis = [f"{_segura(lambda: n.campo(campos[k][2]), '?')} {n.texto(campos[k][1])}"
                     for k in range(c0 - 1, min(c1 - 1, len(campos))) if "<" not in n.texto(campos[k][1])]
        if funcoes or variaveis:
            r.append({"classe": classe.split("`")[0], "base": n.tipo_ref(base) if base else "",
                      "pasta": n.texto(espaco), "funcoes": funcoes, "variaveis": variaveis})
    return r
