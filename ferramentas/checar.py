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
print("OK: %d scripts de HTML e todos os .py conferidos" % len(scripts) if not erros else "PROBLEMAS: %d" % erros)
sys.exit(1 if erros else 0)
