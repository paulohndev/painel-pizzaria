# -*- coding: utf-8 -*-
"""
Vigia do sistema Mariá: o "zelador" que fica ligado desde que o Windows liga.

Ele não faz o trabalho em si: liga o serviço (servico.py, que busca os pedidos, gera o painel,
serve http://127.0.0.1:8766, manda as mensagens...) e cuida dele:

  - se o serviço cair, liga de novo sozinho em poucos segundos;
  - quando o programa se atualiza, o serviço pede para ser religado e volta já com a versão nova;
  - se uma versão nova não conseguir ligar, volta sozinho para a versão anterior;
  - se o serviço não consegue ficar de pé, continua procurando uma correção no GitHub.

Este arquivo é pequeno e quase nunca muda, de propósito.

    pythonw vigia.py           (normal: sem janela, grava dados/vigia.log)
    python vigia.py --janela   (mostra o que está fazendo, para testes)
    python vigia.py --abrir    (liga, se não estiver ligado, e abre o painel)
"""
import importlib
import os
import socket
import subprocess
import sys
import time
import webbrowser
from datetime import datetime

PASTA = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PASTA)
os.makedirs(os.path.join(PASTA, "dados"), exist_ok=True)

PORTA = int(os.environ.get("PIZZARIA_PORTA", "8766"))
ENDERECO = "http://127.0.0.1:%d/" % PORTA
REINICIAR = 3          # código de saída do serviço que quer ser religado (atualização, pedido do dono)
FICOU_DE_PE = 120      # segundos ligado para a versão ser considerada boa

JANELA = "--janela" in sys.argv
if not JANELA or sys.stdout is None:
    _log = open(os.path.join(PASTA, "dados", "vigia.log"), "a", encoding="utf-8", buffering=1)
    sys.stdout = sys.stderr = _log


def log(msg):
    print("%s  [vigia] %s" % (datetime.now().strftime("%d/%m %H:%M:%S"), msg), flush=True)


def trava_unica():
    """Garante um vigia só: segura uma porta vizinha. Se já estiver ocupada, outro vigia está cuidando."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", PORTA + 1))
        s.listen(1)
        return s
    except OSError:
        s.close()
        return None


def porta_em_uso():
    s = socket.socket()
    s.settimeout(1)
    try:
        return s.connect_ex(("127.0.0.1", PORTA)) == 0
    finally:
        s.close()


def repo_config():
    try:
        import comum
        cp = comum.ler_config()
        if not comum.sim(cp.get("atualizacao", "ativo", fallback="sim")):
            return None
        return cp.get("atualizacao", "repositorio", fallback="").strip()
    except Exception:
        return ""


def procurar_correcao():
    """Quando o serviço não consegue ligar, o próprio vigia procura uma versão nova."""
    repo = repo_config()
    if repo is None:
        return False
    try:
        import atualizador
        importlib.reload(atualizador)
        return atualizador.verificar(repo, log)
    except Exception as e:
        log("procura de correção falhou: %s" % e)
        return False


def main():
    trava = trava_unica()
    if trava is None:
        if "--abrir" in sys.argv:
            webbrowser.open(ENDERECO)
        return 0
    if porta_em_uso():
        # um serviço de versão antiga (sem vigia) ainda está terminando: espera ele sair
        for _ in range(30):
            time.sleep(1)
            if not porta_em_uso():
                break
    args = [a for a in sys.argv[1:] if a != "--abrir"]
    abrir = "--abrir" in sys.argv
    meu_arquivo = os.path.getmtime(os.path.abspath(__file__))
    quedas = []          # horários das últimas quedas rápidas
    ult_procura = 0
    log("vigia ligado (porta %d)" % PORTA)
    while True:
        cmd = [sys.executable, os.path.join(PASTA, "servico.py"), "--filho", str(os.getpid())] + args + (["--abrir"] if abrir else [])
        abrir = False
        flags = 0x08000000 if os.name == "nt" and not JANELA else 0  # sem janela
        inicio = time.time()
        try:
            # sem janela: o que o serviço escrever (inclusive um erro ao ligar) vai para o mesmo vigia.log
            saida = None if JANELA else sys.stdout
            codigo = subprocess.call(cmd, cwd=PASTA, creationflags=flags, stdout=saida, stderr=saida)
        except OSError as e:
            log("não consegui ligar o serviço: %s" % e)
            codigo = -1
        durou = time.time() - inicio

        try:
            import atualizador
            importlib.reload(atualizador)
        except Exception:
            atualizador = None

        if codigo == REINICIAR:
            log("serviço pediu para ser religado")
            quedas = []
        else:
            log("o serviço parou (código %s, depois de %d s)" % (codigo, durou))
            recente = atualizador.atualizacao_recente(600) if atualizador else None
            if recente and durou < FICOU_DE_PE:
                if atualizador.restaurar(log):
                    quedas = []
                    continue
            quedas = [q for q in quedas if time.time() - q < 600] + [time.time()]
            espera = min(60, 3 * len(quedas))
            if len(quedas) >= 3 and time.time() - ult_procura > 120:
                ult_procura = time.time()
                log("o serviço caiu %d vezes em 10 min: procurando uma correção no GitHub" % len(quedas))
                if procurar_correcao():
                    espera = 1
            time.sleep(espera)

        # o próprio vigia mudou (raro): liga um vigia novo e sai
        try:
            if os.path.getmtime(os.path.abspath(__file__)) != meu_arquivo:
                log("vigia atualizado: religando o vigia")
                trava.close()
                subprocess.Popen([sys.executable, os.path.abspath(__file__)] + args, cwd=PASTA,
                                 creationflags=(0x00000008 | 0x08000000) if os.name == "nt" else 0)
                return 0
        except OSError:
            pass


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        import traceback
        log("vigia parou com erro:\n" + traceback.format_exc())
        raise
