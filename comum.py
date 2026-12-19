# -*- coding: utf-8 -*-
"""
Peças usadas por vários arquivos do sistema.

Leitura do config.ini à prova de erro: toda vez que o config.ini é lido sem problema, uma cópia dele
fica guardada em dados\\config.ini.bom. Se um dia o config.ini estragar (por exemplo, sobrescrito por
outra coisa no Bloco de Notas), o sistema continua funcionando com essa última cópia boa e avisa.
O config.ini em si nunca é reescrito por aqui.
"""
import configparser
import os
import threading

PASTA = os.path.dirname(os.path.abspath(__file__))
PASTA_DADOS = os.path.join(PASTA, "dados")
CAMINHO_CONFIG = os.path.join(PASTA, "config.ini")
CAMINHO_BOM = os.path.join(PASTA_DADOS, "config.ini.bom")

DIAS = ["segunda", "terça", "quarta", "quinta", "sexta", "sábado", "domingo"]          # weekday() do Python
DIAS_JS = ["domingo", "segunda", "terça", "quarta", "quinta", "sexta", "sábado"]       # getDay() do navegador
NAO = ("nao", "não", "n", "no", "0", "false")

# Situação do config.ini na última leitura: "" = tudo certo; senão, o texto do aviso
AVISO_CONFIG = {"texto": "", "trava": threading.Lock()}


def primeiro_nome(nome):
    p = (nome or "").strip().split()
    return p[0].capitalize() if p else ""


def sim(valor, padrao=True):
    """'sim'/'nao' do config.ini -> True/False (vazio = padrão)."""
    v = str(valor or "").strip().lower()
    if not v:
        return padrao
    return v not in NAO


def _parser():
    return configparser.ConfigParser(interpolation=None)


def _ler_texto(caminho):
    with open(caminho, encoding="utf-8-sig") as f:
        return f.read()


def ler_config(padrao_texto=""):
    """ConfigParser com o config.ini (por cima de padrao_texto). Se o config.ini estiver estragado,
    usa a última cópia boa e deixa o aviso em AVISO_CONFIG."""
    cp = _parser()
    if padrao_texto:
        cp.read_string(padrao_texto)
    aviso = ""
    try:
        texto = _ler_texto(CAMINHO_CONFIG)
        teste = _parser()
        teste.read_string(texto)
        if not teste.sections():
            raise configparser.Error("o arquivo não tem nenhuma seção")
        cp.read_string(texto)
        _guardar_bom(texto)
    except FileNotFoundError:
        if os.path.exists(CAMINHO_BOM):
            aviso = "O config.ini sumiu da pasta do programa. Estou usando a última cópia boa (dados\\config.ini.bom)."
            _ler_bom(cp)
    except (configparser.Error, UnicodeDecodeError, OSError) as e:
        if not AVISO_CONFIG["texto"]:  # registra o detalhe técnico no log uma vez só
            print("config.ini com problema: %s" % str(e).replace("\n", " ")[:200], flush=True)
        if _ler_bom(cp):
            aviso = ("O config.ini está estragado (parece que outro texto foi salvo por cima dele). O sistema continua funcionando "
                     "com a última cópia boa, guardada em dados\\config.ini.bom. Para consertar, copie esse arquivo de volta para "
                     "a pasta do programa com o nome config.ini.")
        else:
            aviso = "O config.ini está estragado e não há cópia boa guardada. Algumas funções podem não funcionar."
    with AVISO_CONFIG["trava"]:
        AVISO_CONFIG["texto"] = aviso
    return cp


def _ler_bom(cp):
    try:
        cp.read_string(_ler_texto(CAMINHO_BOM))
        return True
    except (OSError, configparser.Error, UnicodeDecodeError):
        return False


def _guardar_bom(texto):
    try:
        if os.path.exists(CAMINHO_BOM) and _ler_texto(CAMINHO_BOM) == texto:
            return
        os.makedirs(PASTA_DADOS, exist_ok=True)
        tmp = CAMINHO_BOM + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(texto)
        os.replace(tmp, CAMINHO_BOM)
    except OSError:
        pass


def aviso_config():
    with AVISO_CONFIG["trava"]:
        return AVISO_CONFIG["texto"]


def versao_local():
    import json
    try:
        with open(os.path.join(PASTA, "versao.json"), encoding="utf-8-sig") as f:
            return str(json.load(f).get("versao") or "0")
    except (OSError, ValueError):
        return "0"
