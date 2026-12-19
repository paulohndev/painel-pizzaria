# -*- coding: utf-8 -*-
"""
Serviço do sistema Mariá. Quem liga e cuida dele é o vigia.py (que o religa se cair).

  - a cada minuto busca no Cardápio Web os pedidos novos ou alterados;
  - aos poucos completa os detalhes que faltam e, uma vez por dia, atualiza
    histórico, clientes e avaliações (o que antes era a atualização das 6h);
  - recalcula os alertas (alertas.py) e, quando aparece algo urgente, mostra uma
    notificação do Windows; clicando nela o painel abre direto no alerta;
  - serve o painel sempre atualizado em http://127.0.0.1:8766 (só neste computador);
  - a cada 2 minutos confere se tem versão nova do programa; quando atualiza, pede ao vigia para ser religado.

    pythonw vigia.py          (normal: o vigia liga este serviço sem janela; tudo vai para dados/vigia.log)
    python vigia.py --janela  (mostra o que está fazendo, para testes)
"""
import base64
import gzip
import json
import re
import os
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import webbrowser
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PASTA = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PASTA)
os.makedirs(os.path.join(PASTA, "dados"), exist_ok=True)

JANELA = "--janela" in sys.argv
if not JANELA or sys.stdout is None:
    _cam = os.path.join(PASTA, "dados", "vigia.log")
    try:
        if os.path.getsize(_cam) > 3_000_000:
            with open(_cam, "rb") as _f:
                _f.seek(-600_000, 2)
                _resto = _f.read()
            with open(_cam, "wb") as _f:
                _f.write(_resto)
    except OSError:
        pass
    _log = open(os.path.join(PASTA, "dados", "vigia.log"), "a", encoding="utf-8", buffering=1)
    sys.stdout = sys.stderr = _log

import comum  # noqa: E402
import pizzaria as P  # noqa: E402
import alertas  # noqa: E402
import ia_painel  # noqa: E402
import ofertas  # noqa: E402
import envios as E  # noqa: E402
import gestao as G  # noqa: E402
from whatsapp import Whats, ErroWhats, numero_br  # noqa: E402
from ia import IA, ErroIA, rotular  # noqa: E402

PORTA = int(os.environ.get("PIZZARIA_PORTA", "8766"))
ENDERECO = "http://127.0.0.1:%d/" % PORTA
INTERVALO_POLLING = int(os.environ.get("PIZZARIA_POLL", "60"))
INTERVALO_RECALCULO = 4 * 60
RECALCULO_MINIMO = 10        # vários cliques seguidos viram um recálculo só
INTERVALO_VERSAO = int(os.environ.get("PIZZARIA_VERSAO_SEG", "120"))
INTERVALO_ARQUIVO = 3600     # painel.html (só usado pelo "Ver painel sem baixar"): no máximo 1x por hora
LOTE_DETALHES = 120          # detalhes atrasados baixados por rodada (~1,5 min)
STATUS_ABERTO = alertas.STATUS_ABERTO

# Ligado pelo vigia.py: "--filho <pid do vigia>". Para ser religado, o serviço sai com o código 3.
PAI = None
if "--filho" in sys.argv:
    try:
        PAI = int(sys.argv[sys.argv.index("--filho") + 1])
    except (IndexError, ValueError):
        PAI = 0
SAIR_PARA_REINICIAR = 3
INICIO = time.time()


def log(msg):
    print("%s  %s" % (datetime.now().strftime("%d/%m %H:%M:%S"), msg), flush=True)


# ------------------------------------------------------------------ banco

ESQUEMA_VIGIA = """
CREATE TABLE IF NOT EXISTS alertas (
    id TEXT PRIMARY KEY, tipo TEXT, prio INTEGER, json TEXT,
    criado TEXT, status TEXT DEFAULT 'nova', notificado INTEGER DEFAULT 0, resolvido_em TEXT
);
CREATE TABLE IF NOT EXISTS contatos (cliente_id TEXT PRIMARY KEY, data TEXT, campanha TEXT);
CREATE TABLE IF NOT EXISTS ia_uso (
    dia TEXT, uso TEXT, modelo TEXT, chamadas INTEGER, entrada INTEGER, saida INTEGER, cache_lido INTEGER, cache_criado INTEGER,
    PRIMARY KEY (dia, uso, modelo)
);
"""

NOMES_USO = {"pergunta": "Chat da Zoe", "dica": "Dicas por página", "mensagem": "Mensagens para clientes", "resumo": "Resumo do dia",
             "ideias": "Ideias para um cliente", "ideias_loja": "Ideias de promoções", "holerite": "Leitura de holerite",
             "envio": "Envio automático (personalizar)", "outros": "Outros"}


def registrar_ia_uso(uso, modelo, entrada, saida, cache_lido, cache_criado):
    db = conectar()
    try:
        db.execute("INSERT INTO ia_uso VALUES (?,?,?,1,?,?,?,?) ON CONFLICT(dia, uso, modelo) DO UPDATE SET "
                   "chamadas=chamadas+1, entrada=entrada+excluded.entrada, saida=saida+excluded.saida, "
                   "cache_lido=cache_lido+excluded.cache_lido, cache_criado=cache_criado+excluded.cache_criado",
                   (datetime.now().strftime("%Y-%m-%d"), uso, modelo, int(entrada), int(saida), int(cache_lido), int(cache_criado)))
        db.commit()
    finally:
        db.close()


def ia_uso_resumo(db, dias=31):
    """Tokens usados pela IA nos últimos dias, por dia e por uso (para a tela de Ajustes)."""
    desde = (datetime.now() - timedelta(days=dias - 1)).strftime("%Y-%m-%d")
    por_dia, por_uso, total = {}, {}, {"chamadas": 0, "entrada": 0, "saida": 0, "cache_lido": 0, "cache_criado": 0}
    modelos = set()
    for dia, uso, modelo, ch, ent, sai, lido, criado in db.execute(
            "SELECT dia, uso, modelo, chamadas, entrada, saida, cache_lido, cache_criado FROM ia_uso WHERE dia >= ? ORDER BY dia", (desde,)):
        modelos.add(modelo)
        for alvo in (por_dia.setdefault(dia, dict.fromkeys(total, 0)), por_uso.setdefault(uso, dict.fromkeys(total, 0)), total):
            alvo["chamadas"] += ch
            alvo["entrada"] += ent
            alvo["saida"] += sai
            alvo["cache_lido"] += lido
            alvo["cache_criado"] += criado
    return {"desde": desde, "total": total, "por_dia": por_dia, "modelos": sorted(modelos),
            "por_uso": [dict(v, uso=k, nome=NOMES_USO.get(k, k)) for k, v in sorted(por_uso.items(), key=lambda x: -(x[1]["entrada"] + x[1]["saida"]))]}


def conectar():
    db = P.abrir_banco("loja.db")
    db.executescript(ESQUEMA_VIGIA)
    return db


def contatos_do_banco(db):
    out = {}
    for cid, data, camp in db.execute("SELECT cliente_id, data, campanha FROM contatos"):
        out[cid] = {"d": data, "c": camp}
    return out


# ------------------------------------------------------------------ notificação do Windows

APP_ID = r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"


def _xml(t):
    return (t or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def notificar(titulo, texto, url):
    if os.name != "nt":
        log("[notificação] %s | %s | %s" % (titulo, texto, url))
        return
    xml = ('<toast activationType="protocol" launch="%s" duration="long"><visual><binding template="ToastGeneric">'
           '<text>%s</text><text>%s</text><text placement="attribution">Painel Mariá</text></binding></visual>'
           '<actions><action content="Ver agora" activationType="protocol" arguments="%s"/></actions>'
           '<audio src="ms-winsoundevent:Notification.Default"/></toast>') % (_xml(url), _xml(titulo), _xml(texto[:180]), _xml(url))
    ps = ("[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null;"
          "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null;"
          "$x = New-Object Windows.Data.Xml.Dom.XmlDocument; $x.LoadXml('%s');"
          "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('%s').Show([Windows.UI.Notifications.ToastNotification]::new($x))"
          ) % (xml.replace("'", "''"), APP_ID)
    cod = base64.b64encode(ps.encode("utf-16-le")).decode("ascii")
    try:
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-EncodedCommand", cod],
                       creationflags=0x08000000, timeout=30, capture_output=True)
    except Exception as e:
        log("não consegui mostrar a notificação: %s" % e)


# ------------------------------------------------------------------ estado compartilhado com o servidor

ESTADO = {"html": None, "versao": 0, "alertas": [], "gerado_em": "", "D": None, "por_chave": {}, "trava": threading.Lock()}


class Vigia:
    def __init__(self, cfg, base, chave):
        self.cfg = cfg
        self.ia = IA(cfg)
        self.ia.ao_usar = registrar_ia_uso
        ESTADO["ia"] = self.ia
        self.api = P.API(base, chave)
        ESTADO["api_ia"] = P.API(base, chave)
        self.db = conectar()
        E.preparar(self.db)
        ESTADO["wh"] = Whats(cfg)
        self.nome_loja = P.meta_get(self.db, "nome_loja") or ""
        self.mudou = True
        self.prox = {"polling": 0, "recalculo": 0, "avaliacoes": time.time() + 120, "backlog": time.time() + 30,
                     "diario": time.time() + 60, "versao": time.time() + 60, "loja": time.time() + 90}
        self.ult_recalculo = 0
        self.ult_arquivo = 0
        self.ult_versao = {"em": "", "resultado": ""}
        self.ultimo_toast = 0
        self.toasts_prio2_hoje = (datetime.now().date(), 0)

    # ---------- trava compartilhada com o "Atualizar painel" manual
    def trava_alheia(self):
        caminho = os.path.join(P.PASTA_DADOS, "rodando_loja.db.lock")
        if P.TRAVA["caminho"] or not os.path.exists(caminho):
            return False
        try:
            return time.time() - os.path.getmtime(caminho) < 20 * 60
        except OSError:
            return False

    def com_trava(self, func, *a):
        caminho = os.path.join(P.PASTA_DADOS, "rodando_loja.db.lock")
        P.TRAVA["caminho"], P.TRAVA["toque"] = caminho, 0
        P.tocar_trava()
        try:
            return func(*a)
        finally:
            P.TRAVA["caminho"] = None
            try:
                os.remove(caminho)
            except OSError:
                pass

    # ---------- pedidos novos (polling)
    def polling(self):
        desde = P.meta_get(self.db, "polling_desde")
        agora = datetime.now()
        params = {}
        if desde:
            d = max(P.parse_dt(desde) - timedelta(minutes=3), agora - timedelta(hours=7, minutes=50))
            params["updated_since"] = d.strftime("%Y-%m-%dT%H:%M:%S-03:00")
        resp = self.api.get("/orders", params)
        lista = resp if isinstance(resp, list) else (resp or {}).get("orders", [])
        novos = []
        for p in lista:
            cur = self.db.execute("SELECT status FROM pedidos WHERE id=?", (p["id"],)).fetchone()
            if cur is None:
                self.db.execute("INSERT INTO pedidos (id,status,order_type,order_timing,sales_channel,created_at,updated_at) VALUES (?,?,?,?,?,?,?)",
                                (p["id"], p.get("status"), p.get("order_type"), p.get("order_timing"), p.get("sales_channel"),
                                 p.get("created_at"), p.get("updated_at")))
                novos.append(p["id"])
            elif cur[0] != p.get("status"):
                self.db.execute("UPDATE pedidos SET status=?, updated_at=?, detalhe_json=NULL WHERE id=?",
                                (p.get("status"), p.get("updated_at"), p["id"]))
                novos.append(p["id"])
        self.db.commit()
        P.meta_set(self.db, "polling_desde", agora.strftime("%Y-%m-%dT%H:%M:%S"))
        for pid in novos[:80]:
            d = self.api.get("/orders/%d" % pid)
            self.db.execute("UPDATE pedidos SET detalhe_json=?, detalhe_em=? WHERE id=?",
                            (json.dumps(d, ensure_ascii=False) if d else "{}", datetime.now().isoformat(timespec="seconds"), pid))
        self.db.commit()
        if novos:
            log("polling: %d pedido(s) novo(s) ou alterado(s)" % len(novos))
            self.mudou = True

    # ---------- detalhes que ficaram para trás (aos poucos)
    def backlog(self):
        if self.trava_alheia():
            return
        ordem = " ".join("WHEN '%s' THEN %d" % (c, i) for i, c in enumerate(P.PRIORIDADE_CANAL))
        ids = [r[0] for r in self.db.execute(
            "SELECT id FROM pedidos WHERE detalhe_json IS NULL AND status='closed' "
            "ORDER BY CASE sales_channel %s ELSE 99 END, created_at DESC LIMIT %d" % (ordem, LOTE_DETALHES))]
        if not ids:
            return

        def baixar():
            for pid in ids:
                d = self.api.get("/orders/%d" % pid)
                self.db.execute("UPDATE pedidos SET detalhe_json=?, detalhe_em=? WHERE id=?",
                                (json.dumps(d, ensure_ascii=False) if d else "{}", datetime.now().isoformat(timespec="seconds"), pid))
            self.db.commit()
        self.com_trava(baixar)
        resta = self.db.execute("SELECT COUNT(*) FROM pedidos WHERE detalhe_json IS NULL AND status='closed'").fetchone()[0]
        log("detalhes atrasados: +%d (faltam %d)" % (len(ids), resta))
        self.mudou = True

    # ---------- uma vez por dia: histórico, clientes, avaliações
    def diario(self):
        hoje = datetime.now().strftime("%Y-%m-%d")
        if P.meta_get(self.db, "diario_em") == hoje or datetime.now().hour < 6 or self.trava_alheia():
            return
        log("atualização diária: histórico, clientes e avaliações")

        def rodar():
            P.sincronizar_historico(self.api, self.db, self.cfg["meses"])
            P.sincronizar_clientes(self.api, self.db)
            P.sincronizar_avaliacoes(self.api, self.db, self.cfg["meses"])
        self.com_trava(rodar)
        P.meta_set(self.db, "diario_em", hoje)
        self.mudou = True

    def loja(self):
        """Cadastro da loja, formas de pagamento, cupons e cardápio (1x por dia)."""
        em = P.meta_get(self.db, "loja_em") or ""
        if em[:10] == datetime.now().strftime("%Y-%m-%d") or self.trava_alheia():
            return
        P.sincronizar_loja(self.api, self.db)
        log("dados da loja, cupons e cardápio atualizados")

    def avaliacoes(self):
        antes = self.db.execute("SELECT COUNT(*) FROM avaliacoes").fetchone()[0]
        P.sincronizar_avaliacoes(self.api, self.db, self.cfg["meses"])
        if self.db.execute("SELECT COUNT(*) FROM avaliacoes").fetchone()[0] != antes:
            self.mudou = True

    # ---------- recalcula painel e alertas
    def recalcular(self):
        D = P.montar_dados(self.db, self.cfg, self.nome_loja)
        cont = contatos_do_banco(self.db)
        cont_dt = {}
        for k, v in cont.items():
            try:
                cont_dt[k] = datetime.strptime(v["d"], "%Y-%m-%d")
            except (ValueError, TypeError):
                pass
        lista = alertas.gerar(D, cont_dt)
        agora_txt = datetime.now().strftime("%Y-%m-%d %H:%M")
        ativos = []
        for a in lista:
            row = self.db.execute("SELECT status, notificado, criado FROM alertas WHERE id=?", (a["id"],)).fetchone()
            if row is None:
                self.db.execute("INSERT INTO alertas (id,tipo,prio,json,criado) VALUES (?,?,?,?,?)",
                                (a["id"], a["tipo"], a["prio"], json.dumps(a, ensure_ascii=False), agora_txt))
                a["status"], a["notificado"], a["criado"] = "nova", 0, agora_txt
            else:
                a["status"], a["notificado"], a["criado"] = row[0], row[1], row[2]
                self.db.execute("UPDATE alertas SET json=? WHERE id=?", (json.dumps(a, ensure_ascii=False), a["id"]))
            if a["status"] == "nova":
                ativos.append(a)
        self.db.commit()
        D["alertas"] = ativos
        D["ao_vivo"] = True
        D["ia"] = {"ativa": self.ia.ativa, "nome": self.ia.nome()}
        regras = E.carregar_regras()
        D["envio"] = E.cadencia(D, self.db, regras)
        wh = ESTADO.get("wh")
        D["envio_cfg"] = {"ativo": bool(wh and wh.ativo), "nome": wh.nome() if wh else "", "regras": regras,
                          "perfis": [[k, n, x] for k, n, x in E.PERFIS]}
        html = G.enxugar(P.html_painel(D))  # logo e fontes vão por /r/ (o navegador guarda)
        html_gz = gzip.compress(html.encode("utf-8"), 5)  # comprimido uma vez só, servido para todo mundo
        with ESTADO["trava"]:
            ESTADO["html"], ESTADO["html_gz"], ESTADO["alertas"], ESTADO["gerado_em"] = html, html_gz, ativos, D["gerado_em"]
            ESTADO["D"] = D
            ESTADO["por_chave"] = {c.get("chave"): c.get("uniu_em", i) for i, c in enumerate(D["clientes"])}
            ESTADO["versao"] += 1
        if time.time() - self.ult_arquivo > INTERVALO_ARQUIVO:  # a versão em arquivo (8 MB+) fica atual de hora em hora
            self.ult_arquivo = time.time()
            try:
                P.gerar_painel(D, os.path.join(PASTA, "painel.html"))
            except OSError:
                pass
        self.notificar_novos(ativos)

    def notificar_novos(self, ativos):
        c = self.cfg_alertas()
        if not c["ligado"]:
            return
        agora = datetime.now()
        m = agora.hour * 60 + agora.minute
        if not (c["ini"] <= m <= c["fim"]):
            return
        dia, qt2 = self.toasts_prio2_hoje
        if dia != agora.date():
            dia, qt2 = agora.date(), 0
        pend = []
        for a in ativos:
            if a["notificado"]:
                continue
            if a["prio"] == 1 or (a["prio"] == 2 and qt2 < 3):
                pend.append(a)
                if a["prio"] == 2:
                    qt2 += 1
        self.toasts_prio2_hoje = (dia, qt2)
        if not pend or time.time() - self.ultimo_toast < 45:
            return
        if len(pend) == 1:
            a = pend[0]
            notificar(a["titulo"], a["texto"], ENDERECO + "#alerta=" + urllib.parse.quote(a["id"]))
        else:
            vistos_n = []
            for a in pend:
                n = a["primeiro"] or "cliente"
                if n not in vistos_n:
                    vistos_n.append(n)
            nomes = ", ".join(vistos_n[:4])
            notificar("%d oportunidades agora" % len(pend), "%s%s Clique para ver." % (nomes, "…" if len(pend) > 4 else "."),
                      ENDERECO + "#alertas")
        self.ultimo_toast = time.time()
        for a in pend:
            self.db.execute("UPDATE alertas SET notificado=1 WHERE id=?", (a["id"],))
            a["notificado"] = 1
        self.db.commit()

    def cfg_alertas(self):
        cp = comum.ler_config()
        hor = cp.get("alertas", "horario", fallback="09:00-23:30")
        try:
            ini, fim = [P.hora_para_min(x) for x in hor.split("-")]
        except ValueError:
            ini, fim = 9 * 60, 23 * 60 + 30
        return {"ligado": comum.sim(cp.get("alertas", "notificacoes", fallback="sim")), "ini": ini, "fim": fim}

    # ---------- versão nova do programa
    def versao_no_disco(self):
        return comum.versao_local() if os.path.exists(os.path.join(PASTA, "versao.json")) else ""

    def checar_versao(self, forcar=False):
        self.ult_versao["em"] = datetime.now().strftime("%d/%m %H:%M")
        try:
            import atualizador
            cp = comum.ler_config()
            if not comum.sim(cp.get("atualizacao", "ativo", fallback="sim")):
                self.ult_versao["resultado"] = "atualização automática desligada no config.ini"
                return False
            mudou = atualizador.verificar(cp.get("atualizacao", "repositorio", fallback=""), log, forcar=forcar)
            self.ult_versao["resultado"] = "versão nova instalada" if mudou else "já está na versão mais nova"
            return mudou
        except Exception as e:
            log("verificação de versão falhou: %s" % e)
            self.ult_versao["resultado"] = "não consegui verificar"
            return False

    # ---------- laço principal
    def rodar(self):
        log("vigia ligado: %s" % ENDERECO)
        while True:
            agora = time.time()
            try:
                if agora >= self.prox["polling"]:
                    self.prox["polling"] = agora + INTERVALO_POLLING
                    self.polling()
                if agora >= self.prox["avaliacoes"]:
                    self.prox["avaliacoes"] = agora + 15 * 60
                    self.avaliacoes()
                if agora >= self.prox["loja"]:
                    self.prox["loja"] = agora + 3 * 3600
                    self.loja()
                if agora >= self.prox["diario"]:
                    self.prox["diario"] = agora + 15 * 60
                    self.diario()
                if agora >= self.prox["backlog"]:
                    self.prox["backlog"] = agora + 20
                    self.backlog()
                if (self.mudou and agora - self.ult_recalculo >= RECALCULO_MINIMO) or agora >= self.prox["recalculo"]:
                    self.mudou = False
                    self.prox["recalculo"] = agora + INTERVALO_RECALCULO
                    self.ult_recalculo = agora
                    self.recalcular()
                if agora >= self.prox["versao"]:
                    self.prox["versao"] = agora + INTERVALO_VERSAO
                    if self.checar_versao():
                        log("programa atualizado: religando o serviço")
                        reiniciar()
                    elif time.time() - INICIO > 120:
                        try:
                            import atualizador
                            if atualizador.atualizacao_recente(3600):
                                atualizador.confirmar()  # a versão nova ficou de pé: não precisa voltar
                                log("versão %s funcionando" % comum.versao_local())
                        except Exception:
                            pass
                if agora >= self.prox.get("disco", 0):
                    # arquivos do programa trocados direto na pasta (sem passar pelo GitHub): reinicia para usar a versão nova
                    self.prox["disco"] = agora + 60
                    vd = self.versao_no_disco()
                    if not hasattr(self, "versao_carregada"):
                        self.versao_carregada = vd
                    elif vd and vd != self.versao_carregada:
                        log("programa trocado na pasta (%s -> %s): reiniciando o vigia" % (self.versao_carregada, vd))
                        time.sleep(5)  # dá tempo de terminar de copiar todos os arquivos
                        reiniciar()
            except P.ErroAPI as e:
                log("API: %s" % e)
                self.prox["polling"] = time.time() + 180
            except Exception:
                log("erro inesperado:\n" + traceback.format_exc())
                time.sleep(30)
            time.sleep(3)


def reiniciar():
    try:
        SERVIDOR["s"].shutdown()
        SERVIDOR["s"].server_close()
    except Exception:
        pass
    if PAI is not None:
        os._exit(SAIR_PARA_REINICIAR)  # o vigia liga de novo, já com os arquivos novos
    # rodando sem o vigia (servico.py direto, só em testes): liga o vigia, que cuida do resto
    flags = 0x00000008 | 0x08000000 if os.name == "nt" else 0  # DETACHED_PROCESS | CREATE_NO_WINDOW
    args = [a for a in sys.argv[1:]]
    subprocess.Popen([sys.executable, os.path.join(PASTA, "vigia.py")] + args, cwd=PASTA, creationflags=flags)
    os._exit(0)


def pai_vivo(pid):
    if os.name == "nt":
        import ctypes
        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            cod = ctypes.c_ulong()
            k.GetExitCodeProcess(h, ctypes.byref(cod))
            return cod.value == 259  # STILL_ACTIVE
        finally:
            k.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def vigiar_pai():
    """Se o vigia for desligado, o serviço sai junto (para não ficar um serviço solto segurando a porta)."""
    while True:
        time.sleep(10)
        if PAI and not pai_vivo(PAI):
            log("o vigia foi desligado: saindo também")
            os._exit(0)


# ------------------------------------------------------------------ servidor local

SERVIDOR = {}


class Painel(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _host_ok(self):
        return (self.headers.get("Host") or "").split(":")[0] in ("127.0.0.1", "localhost")

    def _aceita_gzip(self):
        return "gzip" in (self.headers.get("Accept-Encoding") or "").lower()

    def _bytes(self, b, tipo, code=200, extra=None, gz=None, cache="no-store"):
        """Envia a resposta; texto grande vai comprimido (o painel cai de ~9 MB para ~1,5 MB)."""
        comprimir = self._aceita_gzip() and (gz is not None or (len(b) > 2048 and tipo.split("/")[0] in ("text", "application")
                                                                and "pdf" not in tipo and "octet" not in tipo))
        if comprimir:
            b = gz if gz is not None else gzip.compress(b, 5)
        self.send_response(code)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", cache)
        if comprimir:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        for k, x in (extra or {}).items():
            self.send_header(k, x)
        self.end_headers()
        self.wfile.write(b)

    def _redir(self, para):
        self.send_response(302)
        self.send_header("Location", para)
        self.end_headers()

    def _gestao_get(self, u):
        q = urllib.parse.parse_qs(u.query)
        app, rel = (q.get("app") or [""])[0], (q.get("p") or [""])[0]
        cfg = ESTADO["vigia"].cfg
        try:
            if u.path == "/api/gestao/dados":
                return self._json(G.dados(cfg))
            if u.path == "/api/gestao/info":
                return self._json(G.info(cfg, app, rel))
            if u.path == "/api/gestao/lista":
                return self._json(G.listar(cfg, app, rel))
            if u.path == "/api/gestao/arq":
                b, mt = G.ler(cfg, app, rel)
                tipo = {"json": "application/json", "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
                        "pdf": "application/pdf"}.get(rel.rsplit(".", 1)[-1].lower(), "application/octet-stream")
                return self._bytes(b, tipo, extra={"X-Mtime": str(mt)})
            if u.path == "/api/gestao/vendas":
                db = conectar()
                try:
                    dias = max(1, min(400, int((q.get("dias") or ["120"])[0])))
                    return self._json(G.vendas_por_dia(db, cfg, dias, P.parse_dt, P.turno_de))
                finally:
                    db.close()
        except G.ErroGestao as e:
            return self._json({"erro": str(e)}, e.codigo)
        except (OSError, ValueError) as e:
            log("Gestão: erro ao ler (%s)" % e)
            return self._json({"erro": "erro ao ler"}, 500)
        return self._json({"erro": "não encontrado"}, 404)

    def _gestao_post(self, u, corpo):
        q = urllib.parse.parse_qs(u.query)
        app, rel = (q.get("app") or [""])[0], (q.get("p") or [""])[0]
        cfg = ESTADO["vigia"].cfg
        try:
            if u.path == "/api/gestao/arq":
                base = self.headers.get("X-Base-Mtime")
                try:
                    base = int(base) if base not in (None, "") else None
                except ValueError:
                    base = None
                mt = G.gravar(cfg, app, rel, corpo, base)
                return self._json({"ok": True, "mtime": mt})
            elif u.path == "/api/gestao/pasta":
                G.criar_pasta(cfg, app, rel)
            elif u.path == "/api/gestao/apagar":
                G.apagar(cfg, app, rel)
            else:
                return self._json({"erro": "não encontrado"}, 404)
            return self._json({"ok": True})
        except G.ErroGestao as e:
            if e.codigo == 409:
                log("Gestão: %s/%s mudou em outra janela; esta não gravou por cima" % (app, rel))
            return self._json({"erro": str(e)}, e.codigo)
        except OSError as e:
            log("Gestão: erro ao gravar %s/%s (%s)" % (app, rel, e))
            return self._json({"erro": "não consegui gravar"}, 500)

    def _json(self, obj, code=200):
        self._bytes(json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", code)

    def do_GET(self):
        if not self._host_ok():
            return self._json({"erro": "host"}, 403)
        u = urllib.parse.urlparse(self.path)
        if u.path in ("/", "/index.html", "/gestao"):
            try:
                return self._bytes(G.pagina().encode("utf-8"), "text/html; charset=utf-8")
            except OSError as e:
                log("Gestão: não consegui montar a página (%s); abrindo só o painel" % e)
                return self._redir("/painel")
        if u.path.startswith("/api/gestao/"):
            return self._gestao_get(u)
        if u.path.startswith("/app/"):
            try:
                return self._bytes(G.app_html(u.path[5:]).encode("utf-8"), "text/html; charset=utf-8")
            except G.ErroGestao as e:
                return self._json({"erro": str(e)}, e.codigo)
            except OSError as e:
                log("Gestão: não consegui abrir o app %s (%s)" % (u.path[5:], e))
                return self._json({"erro": "erro ao ler"}, 500)
        if u.path.startswith("/r/"):
            r = G.recurso(u.path[3:])
            if r is None:
                return self._json({"erro": "não encontrado"}, 404)
            # o nome muda se o conteúdo mudar: o navegador pode guardar para sempre
            return self._bytes(r[1], r[0], cache="public, max-age=31536000, immutable")
        if u.path == "/painel":
            with ESTADO["trava"]:
                html, gz = ESTADO["html"], ESTADO.get("html_gz")
            if html is None:
                html = ("<html><head><meta charset='utf-8'><meta http-equiv='refresh' content='4'></head>"
                        "<body style='font-family:sans-serif;padding:40px;background:#FBF7F2'>Preparando o painel… "
                        "a página atualiza sozinha.</body></html>")
                gz = None
            return self._bytes(html.encode("utf-8") if gz is None or not self._aceita_gzip() else b"",
                               "text/html; charset=utf-8", gz=gz if self._aceita_gzip() else None)
        elif u.path == "/api/estado":
            with ESTADO["trava"]:
                self._json({"versao": ESTADO["versao"], "alertas": ESTADO["alertas"], "gerado_em": ESTADO["gerado_em"],
                            "programa": PROGRAMA["versao"], "ligado_em": PROGRAMA["ligado_em"], "aviso": comum.aviso_config()})
        elif u.path == "/api/sistema":
            return self._json(status_sistema())
        elif u.path == "/sistema":
            return self._bytes(G._arquivo("sistema.html").encode("utf-8"), "text/html; charset=utf-8")
        elif u.path == "/api/ia/resumo":  # só lê o que já foi gerado (gerar custa crédito: só por POST)
            return self._json(*ia_resumo(gerar=False))
        elif u.path == "/api/envios":
            db = conectar()
            try:
                return self._json(E.resumo(db, E.carregar_regras()))
            finally:
                db.close()
        elif u.path == "/api/reservas":
            q = urllib.parse.parse_qs(u.query)
            db = conectar()
            try:
                return self._json({"reservas": E.reservas(db, (q.get("de") or [None])[0], (q.get("ate") or [None])[0],
                                                          (q.get("todas") or [""])[0] == "1")})
            finally:
                db.close()
        elif u.path == "/api/listas":
            db = conectar()
            try:
                return self._json({"listas": E.listas(db)})
            finally:
                db.close()
        elif u.path == "/api/lembretes":
            db = conectar()
            try:
                return self._json({"lembretes": E.lembretes(db, (urllib.parse.parse_qs(u.query).get("todos") or [""])[0] == "1")})
            finally:
                db.close()
        elif u.path == "/api/envios/conexao":
            wh = ESTADO.get("wh")
            ok, txt = wh.conectado() if wh else (False, "desligado")
            return self._json({"ok": ok, "texto": txt, "ativo": bool(wh and wh.ativo), "nome": wh.nome() if wh else ""})
        elif u.path == "/api/envios/cliente":
            q = urllib.parse.parse_qs(u.query)
            db = conectar()
            try:
                return self._json(E.historico_cliente(db, (q.get("id") or [""])[0], (q.get("chave") or [""])[0]))
            finally:
                db.close()
        elif u.path == "/api/cliente":
            chave = (urllib.parse.parse_qs(u.query).get("chave") or [""])[0]
            return self._json(perfil_cliente(chave))
        elif u.path == "/api/contatos":
            db = conectar()
            try:
                self._json(contatos_do_banco(db))
            finally:
                db.close()
        else:
            self._json({"erro": "não encontrado"}, 404)

    def do_POST(self):
        # só aceita chamadas do próprio painel (cabeçalho próprio exige mesma origem)
        if not self._host_ok() or self.headers.get("X-Painel") != "1":
            return self._json({"erro": "proibido"}, 403)
        n = int(self.headers.get("Content-Length") or 0)
        u = urllib.parse.urlparse(self.path)
        if u.path.startswith("/api/gestao/"):
            if n > G.LIMITE:
                return self._json({"erro": "arquivo grande demais"}, 413)
            return self._gestao_post(u, self.rfile.read(n))
        try:
            dado = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
        except ValueError:
            return self._json({"erro": "json"}, 400)
        u = urllib.parse.urlparse(self.path)
        db = conectar()
        try:
            if u.path == "/api/contato":
                cid = str(dado.get("id"))
                if dado.get("on"):
                    db.execute("INSERT OR REPLACE INTO contatos VALUES (?,?,?)", (cid, datetime.now().strftime("%Y-%m-%d"), dado.get("camp") or ""))
                    agora = E.agora_txt()
                    db.execute("INSERT INTO envios (cliente_id, campanha, criado, agendado, enviado, status, via) VALUES (?,?,?,?,?,?,?)",
                               (cid, dado.get("camp") or "", agora, agora, agora, "enviado", "manual"))
                else:
                    db.execute("DELETE FROM contatos WHERE cliente_id=?", (cid,))
                    db.execute("DELETE FROM envios WHERE id = (SELECT id FROM envios WHERE cliente_id=? AND via='manual' AND enviado >= ? "
                               "ORDER BY enviado DESC LIMIT 1)", (cid, datetime.now().strftime("%Y-%m-%d")))
                db.commit()
                pedir_recalculo()
                return self._json({"ok": True})
            if u.path == "/api/alerta":
                aid, acao = dado.get("id"), dado.get("acao")
                st = {"feito": "feita", "ignorar": "ignorada"}.get(acao)
                if not st:
                    return self._json({"erro": "acao"}, 400)
                db.execute("UPDATE alertas SET status=?, resolvido_em=? WHERE id=?", (st, datetime.now().strftime("%Y-%m-%d %H:%M"), aid))
                if acao == "feito" and dado.get("cliente_id") is not None:
                    db.execute("INSERT OR REPLACE INTO contatos VALUES (?,?,?)",
                               (str(dado["cliente_id"]), datetime.now().strftime("%Y-%m-%d"), dado.get("camp") or "alerta"))
                db.commit()
                with ESTADO["trava"]:
                    ESTADO["alertas"] = [a for a in ESTADO["alertas"] if a["id"] != aid]
                    ESTADO["versao"] += 1
                return self._json({"ok": True})
            if u.path in ("/api/ideias/cliente", "/api/ideias/loja"):  # regras locais, não gasta crédito da IA
                with ESTADO["trava"]:
                    Dc = ESTADO["D"]
                    cli = ESTADO["por_chave"].get(str(dado.get("chave") or ""))
                if Dc is None:
                    return self._json({"erro": "O painel ainda está carregando."})
                try:
                    if u.path == "/api/ideias/loja":
                        return self._json(ofertas.ideias_loja(Dc))
                    if cli is None:
                        return self._json({"erro": "Cliente não encontrado."})
                    r = ofertas.ideias_cliente(Dc, cli, perfil_cliente(Dc["clientes"][cli]["chave"]), sugerir_cupom=ia_painel.sugerir_cupom)
                    r.pop("fatos", None)
                    return self._json(r)
                except Exception as e:
                    log("Ideias: erro (%s)" % e)
                    return self._json({"erro": "Não consegui calcular as ideias agora."})
            if u.path == "/api/cupom/sugestao":  # regras locais, não gasta crédito da IA
                with ESTADO["trava"]:
                    Dc = ESTADO["D"]
                    cli = ESTADO["por_chave"].get(str(dado.get("chave") or ""))
                if Dc is None or cli is None:
                    return self._json({"nenhum": True, "motivo": "Cliente não encontrado."})
                return self._json(ia_painel.sugerir_cupom(Dc, cli))
            if u.path == "/api/sistema/reiniciar":
                log("religando o serviço a pedido do dono")
                threading.Timer(1.0, reiniciar).start()
                return self._json({"ok": True})
            if u.path == "/api/sistema/atualizar":
                v = ESTADO.get("vigia")
                if v is None:
                    return self._json({"erro": "O sistema ainda está ligando."})
                if v.checar_versao(forcar=True):
                    log("programa atualizado (pedido do dono): religando o serviço")
                    threading.Timer(1.0, reiniciar).start()
                    return self._json({"atualizou": True})
                return self._json({"atualizou": False, "texto": v.ult_versao["resultado"]})
            if u.path.startswith("/api/ia/"):
                return self._json(*ia_post(u.path, dado))
            if u.path == "/api/lembretes":
                if not E.lembrete_acao(db, dado):
                    return self._json({"erro": "acao"}, 400)
                return self._json({"lembretes": E.lembretes(db, bool(dado.get("todos")))})
            if u.path == "/api/reservas":
                with ESTADO["trava"]:
                    Dr = ESTADO["D"]
                try:
                    r = E.reserva_acao(db, ligar_cliente_reserva(Dr, dict(dado)))
                except (ValueError, TypeError) as e:
                    return self._json({"erro": "Reserva: %s" % e}, 400)
                return self._json({"reserva": r})
            if u.path == "/api/listas":
                lid = E.lista_acao(db, dado)
                if not lid:
                    return self._json({"erro": "acao"}, 400)
                return self._json({"id": lid, "listas": E.listas(db)})
            if u.path.startswith("/api/envios/"):
                return self._json(*envios_post(db, u.path, dado))
            if u.path == "/api/promocoes_casa":
                lista = dado.get("promos")
                if not isinstance(lista, list) or len(lista) > 30:
                    return self._json({"erro": "dados"}, 400)
                limpa = []
                for p in lista:
                    if not isinstance(p, dict) or not str(p.get("nome") or "").strip():
                        continue
                    txt = lambda k, n=300: str(p.get(k) or "").strip()[:n]
                    lst = lambda k: [str(x).strip()[:60] for x in (p.get(k) or []) if str(x).strip()][:20]
                    limpa.append({"id": txt("id", 40) or re.sub(r"\W+", "_", txt("nome").lower())[:40], "nome": txt("nome", 60),
                                  "dias": sorted({int(x) for x in (p.get("dias") or []) if str(x).isdigit() and 0 <= int(x) <= 6}),
                                  "itens": lst("itens"), "cupom": txt("cupom", 40).upper(), "so_proprio": bool(p.get("so_proprio")),
                                  "sabores": lst("sabores"), "oferta": txt("oferta"), "msg": txt("msg", 600)})
                P.salvar_promos(limpa)
                v = ESTADO.get("vigia")
                if v is not None:
                    v.mudou = True
                return self._json({"ok": True})
            if u.path == "/api/vinculo":
                app, princ, dec = str(dado.get("app") or ""), str(dado.get("principal") or ""), dado.get("decisao")
                if not app or dec not in ("sim", "nao"):
                    return self._json({"erro": "dados"}, 400)
                db.execute("INSERT OR REPLACE INTO vinculos VALUES (?,?,?,?)", (app, princ, dec, datetime.now().strftime("%Y-%m-%d %H:%M")))
                db.commit()
                v = ESTADO.get("vigia")
                if v is not None:
                    v.mudou = True
                return self._json({"ok": True})
            return self._json({"erro": "não encontrado"}, 404)
        finally:
            db.close()


# ------------------------------------------------------------------ envios pelo WhatsApp

def pedir_recalculo():
    v = ESTADO.get("vigia")
    if v is not None:
        v.mudou = True


def envios_post(db, caminho, dado):
    regras = E.carregar_regras()
    if caminho == "/api/envios/agendar":
        wh = ESTADO.get("wh")
        if not (wh and wh.ativo):
            return {"erro": "O envio automático ainda não está ligado (seção [whatsapp] do config.ini)."}, 200
        with ESTADO["trava"]:
            D, idx = ESTADO["D"], ESTADO["por_chave"]
        if D is None:
            return {"erro": "O painel ainda está carregando."}, 200
        cad = E.cadencia(D, db, regras)
        forcar = bool(dado.get("forcar"))
        itens, pulados = [], []
        for m in (dado.get("mensagens") or [])[:500]:
            cli = idx.get(str(m.get("chave") or ""))
            texto = str(m.get("texto") or "").strip()[:2000]
            if cli is None or not texto:
                continue
            c = D["clientes"][cli]
            st = cad.get(cli)
            if not st:
                pulados.append({"nome": c.get("nome"), "motivo": "sem telefone"})
                continue
            if st[2] in ("bloqueado", "na_fila", "so_app") or (st[2] in ("aguardar", "pausado") and not forcar):
                pulados.append({"nome": c.get("nome"), "motivo": st[4]})
                continue
            itens.append({"cliente_id": str(c.get("id")), "chave": c.get("chave"), "nome": c.get("nome"),
                          "numero": numero_br(c.get("tel"), c.get("ddi")), "campanha": str(m.get("campanha") or "")[:60],
                          "texto": texto, "ia": bool(dado.get("ia"))})
        if not itens:
            return {"agendados": 0, "pulados": pulados}, 200
        lote, res = E.agendar_ja(db, itens[0], regras) if dado.get("imediato") and len(itens) == 1 else E.agendar(db, itens, regras)
        log("envios: %d mensagem(ns) agendada(s) (lote %s), de %s até %s" % (len(res), lote, res[0][1].strftime("%d/%m %H:%M"),
                                                                            res[-1][1].strftime("%d/%m %H:%M")))
        pedir_recalculo()
        return {"agendados": len(res), "lote": lote, "inicio": E.agora_txt(min(t for _, t in res))[:16],
                "fim": E.agora_txt(max(t for _, t in res))[:16], "pulados": pulados}, 200
    if caminho == "/api/envios/acao":
        acao = dado.get("acao")
        if acao == "pausar":
            P.meta_set(db, "fila_pausada", "pausada por você")
        elif acao == "retomar":
            P.meta_set(db, "fila_pausada", "")
            n = E.reagendar_pendentes(db, regras)
            log("envios: fila retomada (%d pendente(s) reespaçada(s))" % n)
        elif acao == "cancelar":
            db.execute("UPDATE envios SET status='cancelado', erro='cancelado por você' WHERE id=? AND status='fila'", (int(dado.get("id") or 0),))
        elif acao == "cancelar_lote":
            db.execute("UPDATE envios SET status='cancelado', erro='cancelado por você' WHERE lote=? AND status='fila'", (str(dado.get("lote") or ""),))
        elif acao == "cancelar_tudo":
            db.execute("UPDATE envios SET status='cancelado', erro='cancelado por você' WHERE status='fila'")
        else:
            return {"erro": "acao"}, 400
        db.commit()
        pedir_recalculo()
        return E.resumo(db, regras), 200
    if caminho == "/api/envios/optout":
        cid = str(dado.get("id") or "")
        if not cid:
            return {"erro": "cliente"}, 400
        if dado.get("bloquear"):
            db.execute("INSERT OR REPLACE INTO optout VALUES (?,?,?)", (cid, E.agora_txt(), "marcado no painel"))
            db.execute("UPDATE envios SET status='cancelado', erro='cliente não quer receber' WHERE cliente_id=? AND status='fila'", (cid,))
        else:
            db.execute("DELETE FROM optout WHERE cliente_id=?", (cid,))
        db.commit()
        pedir_recalculo()
        return {"ok": True}, 200
    if caminho == "/api/envios/regras":
        novo = dado.get("regras") or {}
        r = dict(regras)
        for k in r:
            if k in novo:
                r[k] = novo[k]
        E.salvar_regras(r)
        r = E.carregar_regras()
        E.salvar_regras(r)
        n = E.reagendar_pendentes(db, r) if db.execute("SELECT 1 FROM envios WHERE status='fila' LIMIT 1").fetchone() else 0
        log("envios: regras de frequência atualizadas%s" % (" (%d na fila reespaçadas)" % n if n else ""))
        pedir_recalculo()
        return {"ok": True, "regras": r}, 200
    return {"erro": "não encontrado"}, 404


class Despachante(threading.Thread):
    """Manda as mensagens da fila, uma por vez, no horário agendado e respeitando os limites."""
    def __init__(self):
        super().__init__(daemon=True)
        self.erros_seguidos = 0
        self.avisado = ""

    def pausar(self, db, motivo):
        P.meta_set(db, "fila_pausada", motivo)
        db.commit()
        log("envios: fila pausada — %s" % motivo)
        if self.avisado != motivo:
            self.avisado = motivo
            notificar("Envios pausados", motivo, ENDERECO + "#envios")

    def run(self):
        time.sleep(20)
        while True:
            try:
                self.passo()
            except Exception:
                log("envios: erro inesperado:\n" + traceback.format_exc())
                time.sleep(60)
            time.sleep(15)

    def avisar_lembretes(self):
        agora = datetime.now()
        if agora.hour < 9 or time.time() - getattr(self, "ult_lemb", 0) < 600:
            return
        self.ult_lemb = time.time()
        db = conectar()
        try:
            rows = E.lembretes_a_avisar(db)
        finally:
            db.close()
        if rows:
            nomes = ", ".join(((r[1] or "").split() or ["cliente"])[0] for r in rows[:4]) + (" e mais %d" % (len(rows) - 4) if len(rows) > 4 else "")
            txt = (rows[0][2] or "")[:90] if len(rows) == 1 else "Clique para ver a lista."
            notificar("📌 %d lembrete%s para hoje" % (len(rows), "" if len(rows) == 1 else "s"), "%s. %s" % (nomes, txt), ENDERECO + "#lembretes")

    def passo(self):
        self.avisar_lembretes()
        wh = ESTADO.get("wh")
        if not (wh and wh.ativo):
            return
        db = conectar()
        try:
            if P.meta_get(db, "fila_pausada"):
                return
            agora = datetime.now()
            item = db.execute("SELECT id, cliente_id, chave, numero, campanha, texto, criado, ia FROM envios "
                              "WHERE status='fila' AND agendado <= ? ORDER BY agendado LIMIT 1", (E.agora_txt(agora),)).fetchone()
            if not item:
                return
            eid, cid, chave, numero, camp, texto, criado, usar_ia = item
            regras = E.carregar_regras()
            ini, fim = E.janela(regras)
            m = agora.hour * 60 + agora.minute
            ult = db.execute("SELECT MAX(enviado) FROM envios WHERE via='auto' AND status='enviado'").fetchone()[0]
            ult = E._dt(ult)
            hora = db.execute("SELECT COUNT(*) FROM envios WHERE via='auto' AND status='enviado' AND enviado >= ?",
                              (E.agora_txt(agora - timedelta(hours=1)),)).fetchone()[0]
            dia = db.execute("SELECT COUNT(*) FROM envios WHERE via='auto' AND status='enviado' AND enviado >= ?",
                             (agora.strftime("%Y-%m-%d"),)).fetchone()[0]
            if not (ini <= m < fim) or hora >= regras["por_hora"] or dia >= E.limite_dia(db, regras, agora) or \
                    (ult and agora - ult < timedelta(minutes=regras["intervalo_min"])):
                if (ult and agora - ult < timedelta(minutes=regras["intervalo_min"])):
                    return  # só espera um pouco
                n = E.reagendar_pendentes(db, regras)
                log("envios: fora do horário ou no limite; %d pendente(s) reagendada(s)" % n)
                return
            if db.execute("SELECT 1 FROM optout WHERE cliente_id=?", (str(cid),)).fetchone():
                db.execute("UPDATE envios SET status='cancelado', erro='cliente não quer receber' WHERE id=?", (eid,))
                db.commit()
                return
            with ESTADO["trava"]:
                D, idx = ESTADO["D"], ESTADO["por_chave"]
            cli = idx.get(chave) if chave else None
            if D is not None and cli is not None and camp != "avaliacao":
                ja = [p for p in D["pedidos"] if p[5] == cli and not p[7] and p[0] > (criado or "")[:16]]
                if ja:
                    db.execute("UPDATE envios SET status='cancelado', erro='fez um pedido antes do envio' WHERE id=?", (eid,))
                    db.commit()
                    log("envios: cancelada (cliente pediu antes do envio)")
                    return
            ia = ESTADO.get("ia")
            if usar_ia and ia is not None and ia.ativa and D is not None and cli is not None:
                rotular("envio")
                try:
                    hist, notas = contexto_mensagem(D, cli)
                    r = ia_painel.gerar_mensagem(ia, D, cli, perfil_cliente(chave), "campanha: %s" % (camp or "-"), texto, "",
                                                 historico=hist, notas=notas)
                    if (r.get("texto") or "").strip():
                        texto = r["texto"].strip()
                except Exception as e:
                    log("envios: IA não personalizou (%s); vai a mensagem original" % str(e)[:120])
            try:
                mid = wh.enviar(numero, texto)
            except ErroWhats as e:
                if e.permanente:
                    self.pausar(db, str(e))
                    return
                self.erros_seguidos += 1
                db.execute("UPDATE envios SET status='erro', erro=?, enviado=? WHERE id=?", (str(e)[:300], E.agora_txt(), eid))
                db.commit()
                log("envios: erro ao enviar: %s" % e)
                if self.erros_seguidos >= 3:
                    self.pausar(db, "3 erros seguidos no envio. Último: %s" % str(e)[:150])
                return
            self.erros_seguidos, self.avisado = 0, ""
            agora = datetime.now()
            db.execute("UPDATE envios SET status='enviado', enviado=?, texto=?, msg_id=? WHERE id=?", (E.agora_txt(agora), texto, mid, eid))
            db.execute("INSERT OR REPLACE INTO contatos VALUES (?,?,?)", (str(cid), agora.strftime("%Y-%m-%d"), camp or "envio"))
            db.commit()
            log("envios: mensagem enviada (%s)" % (camp or "-"))
            pedir_recalculo()
        finally:
            db.close()


# ------------------------------------------------------------------ IA

def _ia():
    ia = ESTADO.get("ia")
    if ia is None or not ia.ativa:
        raise ErroIA("A IA ainda não está ligada. Abra o config.ini, preencha a seção [ia] (provedor e chave) e reinicie o vigia.")
    with ESTADO["trava"]:
        D = ESTADO["D"]
    if D is None:
        raise ErroIA("O painel ainda está carregando os dados. Tente de novo em instantes.")
    return ia, D


def ia_resumo(gerar=False, novo=False):
    hoje = datetime.now().strftime("%Y-%m-%d")
    db = conectar()
    try:
        try:
            cache = json.loads(P.meta_get(db, "ia_resumo") or "{}")
        except ValueError:
            cache = {}
        if cache.get("data") == hoje and cache.get("texto") and not novo:
            return cache, 200
        if not gerar:
            ia = ESTADO.get("ia")
            return {"vazio": True, "ativa": bool(ia and ia.ativa)}, 200
        try:
            ia, D = _ia()
            texto = ia_painel.resumo_dia(ia, D)
        except ErroIA as e:
            log("IA: resumo falhou: %s" % e)
            return {"erro": str(e)}, 200
        cache = {"data": hoje, "texto": texto, "em": datetime.now().strftime("%H:%M")}
        P.meta_set(db, "ia_resumo", json.dumps(cache, ensure_ascii=False))
        db.commit()
        log("IA: resumo do dia gerado")
        return cache, 200
    finally:
        db.close()


def ia_post(caminho, dado):
    rotular(caminho.rsplit("/", 1)[-1])
    try:
        ia, D = _ia()
        if caminho == "/api/ia/holerite":
            try:
                r = ia_painel.ler_holerite(ia, dado.get("arquivos") or [])
            except ErroIA as e:
                log("IA: não consegui ler o holerite: %s" % e)
                raise
            log("IA: holerite lido (%d funcionário(s))" % len(r["funcionarios"]))
            return r, 200
        if caminho == "/api/ia/resumo":
            return ia_resumo(gerar=True, novo=bool(dado.get("novo")))
        if caminho == "/api/ia/ideias":
            with ESTADO["trava"]:
                cli = ESTADO["por_chave"].get(str(dado.get("chave") or ""))
            if cli is None:
                return {"erro": "Cliente não encontrado."}, 200
            _h, notas = contexto_mensagem(D, cli)
            r = ia_painel.ideias_zoe(ia, D, cli, perfil_cliente(D["clientes"][cli]["chave"]), notas)
            log("IA: ideias de oferta para 1 cliente")
            return r, 200
        if caminho == "/api/ia/ideias_loja":
            r = ia_painel.ideias_loja_zoe(ia, D)
            log("IA: ideias de promoções novas")
            return r, 200
        if caminho == "/api/ia/mensagem":
            chave = str(dado.get("chave") or "")
            with ESTADO["trava"]:
                cli = ESTADO["por_chave"].get(chave)
            if cli is None:
                return {"erro": "Cliente não encontrado."}, 200
            perfil = perfil_cliente(chave)
            hist, notas = contexto_mensagem(D, cli)
            r = ia_painel.gerar_mensagem(ia, D, cli, perfil, str(dado.get("motivo") or "")[:600],
                                         str(dado.get("referencia") or "")[:800], str(dado.get("tipo") or ""),
                                         str(dado.get("rascunho") or ""), str(dado.get("instrucao") or "")[:1500], hist, notas)
            return r, 200
        if caminho in ("/api/ia/pergunta", "/api/ia/dica"):
            db = conectar()
            try:
                with ESTADO["trava"]:
                    versao = ESTADO["gerado_em"]
                liberar = str((ESTADO["vigia"].cfg.get("ia") or {}).get("dados_pessoais", "")).strip().lower() in ("sim", "s", "yes", "1")
                cfg_g = ESTADO["vigia"].cfg
                try:
                    tg = G.tabelas_ia(cfg_g)
                    extras = {k: (G.ESQUEMA_IA[k], tg.get(k) or []) for k in G.ESQUEMA_IA}
                    assin = G.assinatura(cfg_g)
                except Exception as e:  # o Gestão nunca pode derrubar a IA do painel
                    log("Gestão: não consegui ler os dados para a IA (%s)" % e)
                    extras, assin = {}, ""
                try:
                    extras["mensagens_clientes"] = ia_painel.tabela_mensagens(D)
                except Exception as e:
                    log("IA: não consegui montar o histórico de mensagens (%s)" % e)
                ia_painel.montar_analise(db, D, (versao, assin), liberar, extras)
                if caminho == "/api/ia/dica":
                    aba = str(dado.get("aba") or "")
                    hoje = datetime.now().strftime("%Y-%m-%d")
                    chave_cache = "ia_dica_" + aba
                    try:
                        cache = json.loads(P.meta_get(db, chave_cache) or "{}")
                    except ValueError:
                        cache = {}
                    if cache.get("data") == hoje and not dado.get("novo"):
                        return cache, 200
                    r = ia_painel.dica_pagina(ia, D, aba, str(dado.get("tela") or "")[:3500], liberar, ESTADO.get("api_ia"))
                    cache = {"data": hoje, "em": datetime.now().strftime("%H:%M"), "resposta": r["resposta"], "acoes": r["acoes"]}
                    P.meta_set(db, chave_cache, json.dumps(cache, ensure_ascii=False))
                    db.commit()
                    log("IA: dica da página %s gerada" % aba)
                    return cache, 200
            finally:
                db.close()

            def fazer_lembrete(ids, texto, quando, titulo="", notas=None):
                dbl = conectar()
                try:
                    itens = []
                    for i in ids:
                        c = D["clientes"][i]
                        nota = (notas or {}).get(str(i)) or ""
                        itens.append({"cliente_id": c.get("id"), "chave": c.get("chave"), "nome": c.get("nome"),
                                      "texto": (texto + (" — " + nota if nota else ""))[:1000]})
                    E.lembrete_acao(dbl, {"acao": "salvar_varios", "itens": itens, "texto": texto, "quando": quando,
                                          "grupo_titulo": titulo or texto})
                    return len(itens)
                finally:
                    dbl.close()

            def salvar_lista(titulo, descricao, itens):
                dbl = conectar()
                try:
                    return E.lista_acao(dbl, {"acao": "salvar", "titulo": titulo, "descricao": descricao, "origem": "ia", "itens": itens})
                finally:
                    dbl.close()

            def reservas_zoe(nome, args):
                dbr = conectar()
                try:
                    if nome == "listar_reservas":
                        return E.reservas(dbr, args.get("de"), args.get("ate"))
                    d = dict(args)
                    if nome == "criar_reserva":
                        d.pop("id", None)
                        d["origem"] = "zoe"
                    r = E.reserva_acao(dbr, ligar_cliente_reserva(D, d))
                    log("reserva %s pela Zoe: %s %s %s" % ("anotada" if nome == "criar_reserva" else "alterada", r["data"], r["hora"], r["nome"]))
                    return r
                finally:
                    dbr.close()

            def escrever(cli, instrucao):
                c = D["clientes"][cli]
                hist, notas = contexto_mensagem(D, cli)
                r = ia_painel.gerar_mensagem(ia, D, cli, perfil_cliente(c.get("chave")), "pedido do dono no chat", "", "", "",
                                             instrucao, hist, notas)
                return (r.get("texto") or "").strip()
            r = ia_painel.perguntar(ia, D, dado.get("mensagens") or [], api=ESTADO.get("api_ia"), liberar=liberar,
                                    tela=str(dado.get("tela") or "")[:3500], fazer_lembrete=fazer_lembrete,
                                    salvar_lista=salvar_lista, escrever=escrever, reservas=reservas_zoe,
                                    perfil_de=lambda i: perfil_cliente(D["clientes"][i]["chave"]))
            log("IA: pergunta respondida (%d consulta(s), %d ação(ões))" % (r["consultas"], len(r["acoes"])))
            return r, 200
        return {"erro": "não encontrado"}, 404
    except ErroIA as e:
        log("IA: %s" % e)
        return {"erro": str(e)}, 200
    except Exception as e:  # nunca derrubar o vigia por causa da IA
        log("IA: erro inesperado: %s" % e)
        return {"erro": "Erro inesperado na IA: %s" % e}, 200


STATUS_PT = {"closed": "Concluído", "canceled": "Cancelado", "confirmed": "Em preparo", "waiting_confirmation": "Aguardando",
             "ready": "Pronto", "released": "Saiu p/ entrega", "delivered": "Entregue", "scheduled_confirmed": "Agendado",
             "pending_payment": "Pagamento pendente", "pending_online_payment": "Pagamento pendente", "waiting_to_catch": "Aguardando retirada"}
PAGTO_PT = {"money": "Dinheiro", "pix": "Pix", "credit_card": "Crédito", "debit_card": "Débito", "online_credit_card": "Crédito online",
            "voucher": "Vale-refeição", "meal_voucher": "Vale-refeição", "online_pix": "Pix online"}


def ligar_cliente_reserva(D, d):
    """Liga a reserva a um cliente da base: pelo id do painel (cliente_id vindo da Zoe), pela chave ou pelo telefone."""
    if D is None:
        return d
    cli = None
    ci = d.pop("cliente_id", None)
    if isinstance(ci, int) and 0 <= ci < len(D["clientes"]):
        cli = ci
    elif d.get("chave"):
        with ESTADO["trava"]:
            cli = ESTADO["por_chave"].get(d.get("chave"))
    tel = "".join(ch for ch in str(d.get("telefone") or "") if ch.isdigit())
    if cli is None and len(tel) >= 8:
        for i, c in enumerate(D["clientes"]):
            t = str(c.get("tel") or "")
            if c.get("uniu_em") is None and len(t) >= 8 and t[-8:] == tel[-8:]:
                cli = i
                break
    if cli is not None:
        c = D["clientes"][cli]
        d["chave"] = c.get("chave")
        d["cliente_id"] = str(c.get("id") or "")
        if not tel and c.get("tel"):
            d["telefone"] = c.get("tel")
    return d


def contexto_mensagem(D, cli):
    """Mensagens que o cliente já recebeu e anotações do dono sobre ele (para a IA não repetir e levar em conta)."""
    c = D["clientes"][cli]
    db = conectar()
    try:
        hist = E.historico_cliente(db, c.get("id"), c.get("chave")).get("mensagens") or []
        notas = [r[0] for r in db.execute("SELECT texto FROM lembretes WHERE chave=? AND feito IS NULL AND texto <> '' ORDER BY criado DESC LIMIT 5",
                                          (c.get("chave"),))]
        return hist, notas
    except Exception:
        return [], []
    finally:
        db.close()


def perfil_cliente(chave):
    with ESTADO["trava"]:
        D, idx = ESTADO["D"], ESTADO["por_chave"]
    if D is None or chave not in idx:
        return {"erro": "cliente não encontrado"}
    cli = idx[chave]
    c = D["clientes"][cli]
    pids = [p[11] for p in D["pedidos"] if p[5] == cli and len(p) > 11]
    db = conectar()
    try:
        cad = None
        if c.get("id") is not None:
            r = db.execute("SELECT nome, telefone, email, nascimento, cadastro, pontos, cashback FROM clientes WHERE id=?", (c["id"],)).fetchone()
            if r:
                cad = {"nome": r[0], "telefone": r[1], "email": r[2], "nascimento": r[3], "cadastro": (r[4] or "")[:10], "pontos": r[5], "cashback": r[6]}
        pedidos, enderecos = [], {}
        for i in range(0, len(pids), 400):
            lote = pids[i:i + 400]
            q = "SELECT id, status, sales_channel, order_type, created_at, detalhe_json FROM pedidos WHERE id IN (%s)" % ",".join("?" * len(lote))
            for pid, st, canal, tipo, criado, det in db.execute(q, lote):
                d = json.loads(det) if det else {}
                itens = []
                for it in d.get("items") or []:
                    ops = [o.get("name") for o in (it.get("options") or []) if o.get("name")]
                    itens.append({"n": (it.get("name") or "").strip(), "q": it.get("quantity") or 1, "v": it.get("total_price"),
                                  "o": ops[:8], "obs": it.get("observation")})
                end = d.get("delivery_address") or {}
                if end.get("street") or end.get("neighborhood"):
                    k = "%s, %s · %s" % (end.get("street") or "", end.get("number") or "s/n", end.get("neighborhood") or "")
                    e = enderecos.setdefault(k, {"texto": k, "complemento": end.get("complement") or "", "referencia": end.get("reference") or "",
                                                 "cidade": end.get("city") or "", "vezes": 0, "ultimo": ""})
                    e["vezes"] += 1
                    e["ultimo"] = max(e["ultimo"], (criado or "")[:10])
                end_p = {"texto": k, "complemento": end.get("complement") or "", "referencia": end.get("reference") or ""} if (end.get("street") or end.get("neighborhood")) else None
                pag = [PAGTO_PT.get(x.get("payment_method"), x.get("payment_method") or "") for x in (d.get("payments") or [])]
                cup = next((x.get("coupon_code") or x.get("coupon_name") for x in (d.get("discounts") or []) if x.get("coupon_code") or x.get("coupon_name")), None)
                pedidos.append({"id": pid, "num": d.get("display_id"), "data": (criado or "")[:16].replace("T", " "),
                                "status": STATUS_PT.get(st, st), "cancelado": st == "canceled", "canal": P.CANAIS.get(canal, canal),
                                "tipo": P.TIPOS.get(tipo, tipo), "total": d.get("total"), "taxa": d.get("delivery_fee"),
                                "desconto": sum((x.get("total") or 0) for x in (d.get("discounts") or [])), "cupom": cup,
                                "pagamento": ", ".join(x for x in pag if x), "obs": d.get("observation"), "itens": itens, "end": end_p})
        pedidos.sort(key=lambda x: x["data"], reverse=True)
        av = [{"data": a[0], "nota": a[2], "comentario": a[3], "baixas": a[4]} for a in D.get("avaliacoes") or [] if a[1] == cli]
        cont = db.execute("SELECT data, campanha FROM contatos WHERE cliente_id=?", (str(c.get("id")),)).fetchone()
    finally:
        db.close()
    return {"cliente": c, "cadastro": cad, "pedidos": pedidos, "enderecos": sorted(enderecos.values(), key=lambda e: -e["vezes"]),
            "avaliacoes": av, "contato": {"data": cont[0], "campanha": cont[1]} if cont else None}


PROGRAMA = {"versao": comum.versao_local(), "ligado_em": datetime.now().strftime("%d/%m %H:%M")}


def status_sistema():
    """Situação do sistema para a tela de Ajustes."""
    v = ESTADO.get("vigia")
    with ESTADO["trava"]:
        gerado = ESTADO["gerado_em"]
    ia = ESTADO.get("ia")
    out = {"versao": PROGRAMA["versao"], "ligado_em": PROGRAMA["ligado_em"], "com_vigia": PAI is not None,
           "aviso_config": comum.aviso_config(), "painel_gerado_em": gerado,
           "ultima_verificacao": (v.ult_versao if v else {}), "ia": {"ativa": bool(ia and ia.ativa), "nome": ia.nome() if ia else "",
                  "erro": getattr(ia, "ultimo_erro", None) if ia else None}}
    db = conectar()
    try:
        out["ia_uso"] = ia_uso_resumo(db)
    except Exception as e:
        out["ia_uso"] = {"erro": str(e)}
    finally:
        db.close()
    return out


def porta_em_uso():
    s = socket.socket()
    s.settimeout(1)
    try:
        return s.connect_ex(("127.0.0.1", PORTA)) == 0
    finally:
        s.close()


def main():
    if PAI is not None:
        for _ in range(60):  # ligado pelo vigia: se um serviço antigo ainda está saindo, espera a porta liberar
            if not porta_em_uso():
                break
            time.sleep(1)
    if porta_em_uso():
        # já tem um vigia rodando: só abre o painel
        if "--abrir" in sys.argv:
            webbrowser.open(ENDERECO)
        return 0
    cfg = P.carregar_config()
    teste = "--teste" in sys.argv
    base = os.environ.get("PIZZARIA_URL") or (P.URLS["sandbox"] if teste else P.URLS["producao"])
    chave = P.CHAVE_TESTE if teste else cfg["chave"]
    if not chave:
        log("Falta a chave da API no config.ini. O vigia não pode começar.")
        return 2
    srv = ThreadingHTTPServer(("127.0.0.1", PORTA), Painel)
    SERVIDOR["s"] = srv
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    v = Vigia(cfg, base, chave)
    ESTADO["vigia"] = v
    Despachante().start()
    if PAI:
        threading.Thread(target=vigiar_pai, daemon=True).start()
    if comum.aviso_config():
        log("ATENÇÃO: " + comum.aviso_config())
        notificar("Mariá: confira o config.ini", comum.aviso_config(), ENDERECO + "#sistema")
    if "--abrir" in sys.argv:
        threading.Timer(3, lambda: webbrowser.open(ENDERECO)).start()
    v.rodar()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        log("vigia parou com erro:\n" + traceback.format_exc())
        raise
