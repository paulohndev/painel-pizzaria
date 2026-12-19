# -*- coding: utf-8 -*-
"""
Atualização automática do programa.

A cada poucos minutos o sistema pergunta ao GitHub qual é o último commit do repositório (uma consulta
leve). Só quando ele muda é que baixa o versao.json daquele commit; se a versão for maior que a instalada,
baixa os arquivos que mudaram, confere cada um pelo código SHA-256 e troca.

Antes de trocar, guarda os arquivos atuais em dados/versao_anterior. Se a versão nova não conseguir ligar,
o vigia chama restaurar() e volta sozinho para a anterior (e não tenta instalar de novo aquela versão).

NUNCA mexe no config.ini (onde fica a chave) nem na pasta "dados" (fora a cópia da versão anterior).
Se não tiver internet ou der qualquer erro, segue com a versão atual.
"""
import hashlib
import json
import os
import re
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request

PASTA = os.path.dirname(os.path.abspath(__file__))
PASTA_DADOS = os.path.join(PASTA, "dados")
PASTA_ANTERIOR = os.path.join(PASTA_DADOS, "versao_anterior")
ESTADO = os.path.join(PASTA_DADOS, "atualizacao_estado.json")
MARCA = os.path.join(PASTA_DADOS, "atualizacao_recente.json")

# Repositório padrão (usuario/repositorio). Pode ser trocado no config.ini, seção [atualizacao].
REPO_PADRAO = "paulohndev/painel-pizzaria"
RAMO = "main"

# Só estes tipos de arquivo, só na pasta principal, e nunca o config.ini
PERMITIDO = re.compile(r"^[\w\-() .]+\.(py|html|bat|command|txt|ps1|js|css|svg|png)$", re.UNICODE)
PROIBIDO = {"config.ini", "painel.html", "painel_teste.html", "versao.json"}


def _versao_tupla(v):
    return tuple(int(x) for x in re.findall(r"\d+", str(v or "0")))


def _ler_json(caminho, padrao):
    try:
        with open(caminho, encoding="utf-8-sig") as f:  # aceita arquivo salvo com BOM (Bloco de Notas, PowerShell)
            return json.load(f)
    except (OSError, ValueError):
        return padrao


def _gravar_json(caminho, obj):
    os.makedirs(os.path.dirname(caminho), exist_ok=True)
    tmp = caminho + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, caminho)


def versao_local():
    return str(_ler_json(os.path.join(PASTA, "versao.json"), {}).get("versao") or "0")


def _baixar(url, timeout=20, cab=None):
    h = {"User-Agent": "painel-pizzaria-atualizador", "Cache-Control": "no-cache"}
    h.update(cab or {})
    with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout) as r:
        return r.read()


API = os.environ.get("PIZZARIA_GITHUB_API", "https://api.github.com")  # trocar só em testes


def _ultimo_commit(repo, est):
    """sha do último commit do ramo (consulta leve à API do GitHub: 60 por hora sem login).
    Manda a marca (ETag) da última resposta: quando nada mudou o GitHub responde 304, que não conta
    no limite de 60 por hora. Assim a verificação a cada 2 minutos quase não gasta o limite."""
    cab = {"Accept": "application/vnd.github.sha"}
    if est.get("etag") and est.get("sha") and est.get("sha") != RAMO:
        cab["If-None-Match"] = est["etag"]
    h = {"User-Agent": "painel-pizzaria-atualizador"}
    h.update(cab)
    req = urllib.request.Request("%s/repos/%s/commits/%s" % (API, repo, RAMO), headers=h)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            sha = r.read().decode("ascii").strip()
            etag = r.headers.get("ETag") or ""
    except urllib.error.HTTPError as e:
        if e.code == 304:
            return est["sha"]  # nada mudou (e não gastou o limite)
        raise
    if etag != est.get("etag"):
        est["etag"] = etag
        _gravar_json(ESTADO, est)
    return sha


def verificar(repo, log=print, forcar=False):
    """Retorna True se atualizou algum arquivo (o programa deve reiniciar)."""
    repo = (repo or REPO_PADRAO or "").strip().strip("/")
    custom = os.environ.get("PIZZARIA_UPDATE_URL")  # só para testes
    if not repo and not custom:
        return False
    est = _ler_json(ESTADO, {})
    try:
        if custom:
            base = custom.rstrip("/")
        else:
            try:
                sha = _ultimo_commit(repo, est)
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    return False  # repositório sem nada publicado
                # limite da API: cai para o jeito antigo, mas no máximo a cada 15 min
                if not forcar and time.time() - est.get("fallback_em", 0) < 900:
                    return False
                est["fallback_em"] = time.time()
                _gravar_json(ESTADO, est)
                sha = RAMO
            if sha != RAMO and sha == est.get("sha") and est.get("versao_vista") and not forcar:
                return False  # nada novo no GitHub desde a última olhada
            base = "https://raw.githubusercontent.com/%s/%s" % (repo, sha)
        manifesto = json.loads(_baixar("%s/versao.json?t=%d" % (base, int(time.time())), timeout=10).decode("utf-8-sig"))
    except Exception as e:  # sem internet, GitHub fora do ar etc.
        log("(não consegui verificar atualização: %s)" % e)
        return False

    nova, atual = str(manifesto.get("versao", "0")), versao_local()
    if not custom:
        est["sha"], est["versao_vista"] = sha, nova
        _gravar_json(ESTADO, est)
    if _versao_tupla(nova) <= _versao_tupla(atual):
        return False
    if nova in (est.get("ruins") or []):
        return False  # esta versão já falhou ao ligar aqui: espera a próxima

    arquivos = manifesto.get("arquivos") or {}
    baixados = {}
    for nome, sha_arq in arquivos.items():
        if nome.lower() in PROIBIDO or not PERMITIDO.match(nome) or "/" in nome or "\\" in nome or ".." in nome:
            log("(atualização ignorou um arquivo não permitido: %s)" % nome)
            continue
        caminho = os.path.join(PASTA, nome)
        try:
            with open(caminho, "rb") as f:
                if hashlib.sha256(f.read()).hexdigest() == sha_arq:
                    continue  # já está igual
        except OSError:
            pass
        try:
            dado = _baixar("%s/%s?t=%d" % (base, urllib.parse.quote(nome), int(time.time())))
        except Exception as e:
            log("(atualização cancelada: não consegui baixar %s: %s)" % (nome, e))
            return False
        if hashlib.sha256(dado).hexdigest() != sha_arq:
            log("(atualização cancelada: %s veio diferente do esperado; tento de novo na próxima vez)" % nome)
            return False
        baixados[nome] = dado

    # guarda a versão atual (para poder voltar) e só troca depois que TUDO baixou certo
    novos = guardar_anterior(list(baixados))
    for nome, dado in baixados.items():
        caminho = os.path.join(PASTA, nome)
        tmp = caminho + ".novo"
        with open(tmp, "wb") as f:
            f.write(dado)
        os.replace(tmp, caminho)
    _gravar_json(os.path.join(PASTA, "versao.json"),
                 {"versao": nova, "atualizado_em": time.strftime("%Y-%m-%d %H:%M"), "notas": manifesto.get("notas", "")})
    _gravar_json(MARCA, {"de": atual, "para": nova, "em": time.time(), "novos": novos})
    log("Programa atualizado da versão %s para a %s." % (atual, nova))
    if manifesto.get("notas"):
        log("Novidades: %s" % manifesto["notas"])
    return True


def guardar_anterior(nomes):
    """Copia os arquivos que vão ser trocados (e o versao.json) para dados/versao_anterior.
    Devolve os nomes que ainda não existiam (na volta, eles são apagados)."""
    if os.path.isdir(PASTA_ANTERIOR):
        shutil.rmtree(PASTA_ANTERIOR, ignore_errors=True)
    os.makedirs(PASTA_ANTERIOR, exist_ok=True)
    novos = []
    for nome in list(nomes) + ["versao.json"]:
        origem = os.path.join(PASTA, nome)
        if os.path.isfile(origem):
            shutil.copy2(origem, os.path.join(PASTA_ANTERIOR, nome))
        elif nome != "versao.json":
            novos.append(nome)
    return novos


def atualizacao_recente(segundos=180):
    """A marca da última atualização, se ela aconteceu há pouco (senão None)."""
    m = _ler_json(MARCA, None)
    if m and time.time() - float(m.get("em") or 0) < segundos:
        return m
    return None


def confirmar():
    """A versão nova ligou e ficou de pé: não precisa mais da marca."""
    try:
        os.remove(MARCA)
    except OSError:
        pass


def restaurar(log=print):
    """Volta para a versão anterior (a que estava antes da última atualização). Retorna True se voltou."""
    m = _ler_json(MARCA, None)
    if not m or not os.path.isdir(PASTA_ANTERIOR):
        return False
    for nome in os.listdir(PASTA_ANTERIOR):
        try:
            tmp = os.path.join(PASTA, nome + ".novo")
            shutil.copy2(os.path.join(PASTA_ANTERIOR, nome), tmp)
            os.replace(tmp, os.path.join(PASTA, nome))
        except OSError as e:
            log("(não consegui restaurar %s: %s)" % (nome, e))
    for nome in m.get("novos") or []:
        if PERMITIDO.match(nome) and nome.lower() not in PROIBIDO and os.path.basename(nome) == nome:
            try:
                os.remove(os.path.join(PASTA, nome))
            except OSError:
                pass
    est = _ler_json(ESTADO, {})
    est["ruins"] = sorted(set(est.get("ruins") or []) | {str(m.get("para"))})
    _gravar_json(ESTADO, est)
    confirmar()
    log("A versão %s não conseguiu ligar: voltei para a %s. Ela não será instalada de novo; espero a próxima." % (m.get("para"), m.get("de")))
    return True
