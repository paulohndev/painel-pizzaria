"""Gera versao.json: python ferramentas/manifesto.py <pasta> <versao> "<notas>".
Mantém a lista anterior + todo .py/.html da raiz (e os .js/.css/.svg/.png comuns, se houver)."""
import hashlib
import json
import os
import sys

pasta, versao, notas = sys.argv[1], sys.argv[2], sys.argv[3]
arq = os.path.join(pasta, "versao.json")
antigos = json.load(open(arq, encoding="utf-8")).get("arquivos", {}) if os.path.exists(arq) else {}
NUNCA = {"config.ini", "painel.html", "painel_teste.html", "versao.json"}
nomes = sorted(set(antigos) | {f for f in os.listdir(pasta) if f.endswith((".py", ".html", ".js", ".css", ".svg", ".png"))
                               and os.path.isfile(os.path.join(pasta, f))})
out = {n: hashlib.sha256(open(os.path.join(pasta, n), "rb").read()).hexdigest() for n in nomes
       if os.path.isfile(os.path.join(pasta, n)) and n.lower() not in NUNCA}
with open(arq, "w", encoding="utf-8") as f:
    json.dump({"versao": versao, "notas": notas, "arquivos": out}, f, ensure_ascii=False, indent=1)
print(versao, len(out), "arquivos")
