"""Confere a sintaxe de tudo antes de publicar: python ferramentas/checar.py <pasta>
- cada .py com ast.parse;
- cada <script> de cada .html com o Node (new Function(código)).
Sai com erro (código 1) se achar qualquer problema."""
import ast
import json
import os
import re
import subprocess
import sys
import tempfile

pasta = sys.argv[1] if len(sys.argv) > 1 else "."
erros = 0
for n in sorted(os.listdir(pasta)):
    p = os.path.join(pasta, n)
    if n.endswith(".py"):
        try:
            ast.parse(open(p, encoding="utf-8").read(), n)
        except SyntaxError as e:
            print("ERRO", n, e)
            erros += 1
scripts = []
for n in sorted(os.listdir(pasta)):
    if not n.endswith(".html") or n.lower() in ("painel.html", "painel_teste.html"):
        continue
    t = open(os.path.join(pasta, n), encoding="utf-8").read()
    for i, m in enumerate(re.finditer(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", t, re.S)):
        tipo = re.search(r'type="([^"]+)"', m.group(0)[:80])
        if tipo and "javascript" not in tipo.group(1) and "module" not in tipo.group(1):
            continue
        scripts.append({"arq": n, "i": i, "cod": m.group(1).replace("__APPS__", "{}").replace("/*__DADOS__*/null", "null")})
js = ("const L=process.argv[1];let e=0;for(const s of JSON.parse(require('fs').readFileSync(L,'utf8'))){"
      "try{new Function(s.cod)}catch(x){e++;console.log('ERRO',s.arq,'script',s.i,x.message)}}process.exit(e?1:0)")
with tempfile.TemporaryDirectory() as d:
    lista = os.path.join(d, "s.json")
    with open(lista, "w", encoding="utf-8") as f:
        json.dump(scripts, f)
    node = "node"
    for c in (r"C:\Program Files\nodejs\node.exe",):
        if os.path.exists(c):
            node = c
    r = subprocess.run([node, "-e", js, lista])
    erros += r.returncode

# ---- funções gêmeas: o Painel geral tem uma cópia da lógica da Equipe (folha, 13º, férias) e os apps repetem
# funções entre si. Se uma mudar só de um lado, avisa (não bloqueia: às vezes a diferença é de propósito).
def funcoes(txt):
    out = {}
    for m in re.finditer(r"function\s+([A-Za-z_$][\w$]*)\s*\(", txt):
        i = txt.find("{", m.end())
        if i < 0:
            continue
        n, j = 0, i
        while j < len(txt):
            ch = txt[j]
            if ch == "{":
                n += 1
            elif ch == "}":
                n -= 1
                if n == 0:
                    break
            j += 1
        out.setdefault(m.group(1), re.sub(r"\s+", "", txt[m.start():j + 1]))
    return out


import hashlib

GEMEAS = [("gestao_equipe.html", "gestao_painel.html"), ("gestao_fichas.html", "gestao_painel.html")]
REF = os.path.join(pasta, "ferramentas", "gemeas.txt")
h8 = lambda s: hashlib.sha1(s.encode("utf-8")).hexdigest()[:10]
cache, atual = {}, {}
for a, b in GEMEAS:
    fa = cache.setdefault(a, funcoes(open(os.path.join(pasta, a), encoding="utf-8").read()))
    fb = cache.setdefault(b, funcoes(open(os.path.join(pasta, b), encoding="utf-8").read()))
    for n in set(fa) & set(fb):
        atual["%s|%s|%s" % (a, b, n)] = "%s %s %s" % (h8(fa[n]), h8(fb[n]), "igual" if fa[n] == fb[n] else "diferente")
if "--aceitar" in sys.argv or not os.path.exists(REF):
    with open(REF, "w", encoding="utf-8") as f:
        f.write("# estado das funções gêmeas (gerado por: python ferramentas/checar.py . --aceitar)\n")
        for k in sorted(atual):
            f.write("%s %s\n" % (k, atual[k]))
    print("estado das funções gêmeas guardado em ferramentas/gemeas.txt")
else:
    antes = {}
    for linha in open(REF, encoding="utf-8"):
        if linha.strip() and not linha.startswith("#"):
            k, v = linha.strip().split(" ", 1)
            antes[k] = v
    mudou = sorted(k for k in atual if antes.get(k) != atual[k])
    for k in mudou:
        a, b, n = k.split("|")
        lado = [x for x, i in ((a, 0), (b, 1)) if (antes.get(k) or "- - -").split()[i] != atual[k].split()[i]]
        print("AVISO: função %s mudou em %s (gêmea em %s e %s, agora %s)" % (n, " e ".join(lado) or "?", a, b, atual[k].split()[2]))
    if mudou:
        print("  -> Confira se a mesma mudança precisa ir para o outro arquivo (o Painel geral tem uma cópia da lógica da Equipe")
        print("     e das Fichas). Depois de conferir, rode: python ferramentas/checar.py . --aceitar")

print("OK: %d scripts de HTML e todos os .py conferidos" % len(scripts) if not erros else "PROBLEMAS: %d" % erros)
sys.exit(1 if erros else 0)
