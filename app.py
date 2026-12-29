import os
import sys 
import time
import json
import sqlite3
import threading
import concurrent.futures
from datetime import datetime, timezone, timedelta  

import requests

# Brasil não tem mais horário de verão desde 2019,
# então um offset fixo de UTC-3 é sempre correto
# (evita depender de tzdata instalado no servidor do Render).
FUSO_BR = timezone(timedelta(hours=-3))

import hmac

from flask import Flask, jsonify, request, Response
from iqoptionapi.stable_api import IQ_Option

app = Flask(__name__)


# ------------------------------------------------------------
# SENHA DAS ROTAS DE ADMINISTRAÇÃO
# ------------------------------------------------------------
# As rotas que forçam login na corretora (/teste-cru e
# /diagnostico?testar=1) ou testam nomes de ativos (/testar-ativos)
# só abrem com senha. Antes qualquer pessoa com o endereço podia
# forçar logins seguidos e fazer a IQ Option bloquear a conta.
#
# O navegador pede usuário e senha numa janelinha: o usuário pode
# ser qualquer coisa, a senha é a do ADMIN_SENHA.
#
# Sem ADMIN_SENHA no Render, essas rotas ficam FECHADAS para todo
# mundo (é o jeito seguro de falhar).
ADMIN_SENHA = (os.getenv("ADMIN_SENHA") or "").strip()


def _exigir_admin():
    """None se a senha confere. Senão, a resposta de bloqueio."""

    if not ADMIN_SENHA:
        return Response(
            "Rota fechada: configure ADMIN_SENHA no Render.", 403
        )

    auth = request.authorization
    senha = (auth.password if auth else "") or ""

    if not hmac.compare_digest(senha.encode(), ADMIN_SENHA.encode()):
        return Response(
            "Senha necessária.",
            401,
            {"WWW-Authenticate": 'Basic realm="admin"'},
        )

    return None


@app.after_request
def adicionar_cors(resposta):
    """Permite que o painel web consulte esta API a partir de outro domínio."""
    resposta.headers["Access-Control-Allow-Origin"] = "*"
    resposta.headers["Access-Control-Allow-Methods"] = "GET, OPTIONS"
    resposta.headers["Access-Control-Allow-Headers"] = "Content-Type, Accept"
    resposta.headers["Cache-Control"] = "no-store"
    return resposta

# ============================================================
# TELEGRAM — SINAL (IMAGEM + CARTÃO) E RESULTADO (COM GALE)
# ============================================================
#
# Manda uma mensagem com FOTO pro Telegram: uma pro sinal
# (seta CALL/PUT) e outra pro resultado (WIN/LOSS), igual ao
# formato original do canal.
#
# As variáveis TELEGRAM_BOT_TOKEN e TELEGRAM_CHAT_ID já devem
# estar configuradas no Render (Settings -> Environment). Se
# não estiverem, o envio é silenciosamente pulado — a análise
# de sinais nunca pode quebrar por causa do Telegram.
#
# As imagens (call_dw.webp, put_dw.webp, win_dw.webp, gale1_dw.webp,
# gale2_dw.webp, loss_dw.webp, empata_dw.webp) precisam estar na raiz
# do repositório, do lado do app.py — é de lá que elas são
# lidas e enviadas pro Telegram.

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")

DIRETORIO_APP = os.path.dirname(os.path.abspath(__file__))

IMAGENS_TELEGRAM = {
    "call": os.path.join(DIRETORIO_APP, "call_dw.webp"),
    "put": os.path.join(DIRETORIO_APP, "put_dw.webp"),
    "win": os.path.join(DIRETORIO_APP, "win_dw.webp"),
    "win_g1": os.path.join(DIRETORIO_APP, "gale1_dw.webp"),
    "win_g2": os.path.join(DIRETORIO_APP, "gale2_dw.webp"),
    "loss": os.path.join(DIRETORIO_APP, "loss_dw.webp"),
    "empate": os.path.join(DIRETORIO_APP, "empata_dw.webp"),
}

# Pool próprio, separado do de candles, pra um Telegram lento
# nunca competir com a busca de dados por vagas de thread.
#
# max_workers=1 DE PROPÓSITO: cada card é sticker + texto, em
# duas chamadas separadas à API do Telegram. Com mais de uma
# vaga, cards de pares diferentes rodavam em paralelo e os
# stickers chegavam todos juntos, antes dos textos — bagunçado.
# Com 1 vaga só, um card inteiro (sticker + texto) termina
# antes do próximo começar, então a ordem sempre sai certinha.
_executor_telegram = concurrent.futures.ThreadPoolExecutor(
    max_workers=1
)


# ------------------------------------------------------------
# QUANDO PODE TENTAR DE NOVO — E QUANDO NÃO PODE
# ------------------------------------------------------------
# A versão anterior tentava de novo em QUALQUER falha, inclusive
# quando o Telegram demorava para RESPONDER. Só que "demorou para
# responder" não quer dizer "não chegou": muitas vezes a mensagem
# já tinha sido entregue no grupo, a confirmação é que atrasou.
#
# Resultado: o texto saía DUAS vezes. E com o sticker era pior —
# o robô achava que o sticker tinha falhado e mandava a MESMA
# imagem de novo como foto. O grupo via a seta duplicada.
#
# Agora só tenta de novo quando é CERTO que não chegou:
#   - não conseguiu nem conectar (ConnectTimeout);
#   - o Telegram pediu para esperar (429, "muitas mensagens");
#   - o Telegram respondeu com erro interno (5xx).
# Se a mensagem foi enviada e a resposta só demorou, NÃO repete.

ENVIADO = "enviado"      # o Telegram confirmou
TALVEZ = "talvez"        # foi enviado, a confirmação não veio
FALHOU = "falhou"        # certeza de que não chegou
RECUSADO = "recusado"    # o Telegram recusou o conteúdo (400)


# 18/12/2026: o PUT das 10:07 (USDCAD) chegou sem o cartão de texto,
# e o log não mostrou nada. Qualquer queda de conexão caía no
# "except Exception" calado e virava TALVEZ, sem tentar de novo.
# Agora:
#   - NÃO CONECTOU (DNS, recusou, TLS falhou): é certo que o pedido não
#     saiu, então tenta de novo, como no ConnectTimeout;
#   - CAIU NO MEIO: pode ter chegado. O cartão de texto tenta de novo
#     (repetir_se_caiu=True: cartão repetido é melhor que seta sozinha);
#     sticker e foto não repetem, para a imagem não sair duplicada;
#   - todo erro de conexão agora aparece no log (sem o token).

def _erro_telegram_curto(erro):
    """Erro em uma linha, SEM o token do bot (a URL do erro traz o token)."""

    texto = type(erro).__name__ + ": " + str(erro)

    if TELEGRAM_BOT_TOKEN:
        texto = texto.replace(TELEGRAM_BOT_TOKEN, "***")

    return texto[:160]


def _conexao_nem_abriu(erro):
    """True quando é CERTO que o pedido não saiu daqui."""

    try:
        from urllib3.exceptions import (
            ConnectTimeoutError,
            MaxRetryError,
            NewConnectionError,
            SSLError as Urllib3SSLError,
        )

        causa = erro.args[0] if erro.args else None

        if isinstance(causa, MaxRetryError):
            causa = causa.reason

        if isinstance(causa, (NewConnectionError, ConnectTimeoutError, Urllib3SSLError)):
            return True
    except Exception:
        pass

    if isinstance(erro, requests.exceptions.SSLError):
        return True

    texto = repr(erro)

    return any(
        pedaco in texto
        for pedaco in (
            "Failed to establish a new connection",
            "NameResolutionError",
            "name resolution",
            "getaddrinfo failed",
        )
    )


def _post_telegram(metodo, tentativas=3, repetir_se_caiu=False, **kwargs):
    """Faz o pedido ao Telegram. Devolve (estado, json_ou_None).

    repetir_se_caiu: se a conexão cair no meio, tenta de novo em vez
    de devolver TALVEZ na hora. Só para o texto do cartão.
    """

    url = "https://api.telegram.org/bot" + TELEGRAM_BOT_TOKEN + "/" + metodo

    # Alguma tentativa pode ter chegado ao Telegram? Se sim, o fim
    # é TALVEZ, nunca FALHOU (FALHOU apaga o sticker do cartão).
    pode_ter_chegado = False

    for numero in range(max(1, tentativas)):

        espera = 2

        try:
            # Arquivo precisa voltar ao começo a cada tentativa.
            for arquivo in (kwargs.get("files") or {}).values():
                try:
                    arquivo.seek(0)
                except Exception:
                    pass

            resposta = requests.post(url, timeout=(5, 20), **kwargs)

            if resposta.ok:
                try:
                    return ENVIADO, resposta.json()
                except Exception:
                    return ENVIADO, None

            if resposta.status_code == 400:
                print("TELEGRAM:", metodo, "recusado (400) —", str(resposta.text)[:120])
                return RECUSADO, None

            if resposta.status_code == 429:
                try:
                    espera = int(resposta.json()["parameters"]["retry_after"])
                except Exception:
                    espera = 3
                espera = max(1, min(espera, 15))
            elif resposta.status_code < 500:
                # 401, 403, 404...: insistir não resolve.
                print("TELEGRAM:", metodo, "erro", resposta.status_code)
                return FALHOU, None

        except requests.exceptions.ConnectTimeout:
            # nem conectou: com certeza não chegou
            print("TELEGRAM:", metodo, "não conectou (tempo) — tentativa", numero + 1)

        except requests.exceptions.ReadTimeout:
            # Enviou, mas a resposta não veio. Pode ter chegado.
            # Repetir arriscaria duplicar no grupo.
            print("TELEGRAM:", metodo, "sem confirmação — não vou repetir.")
            return TALVEZ, None

        except requests.exceptions.ConnectionError as erro:
            if _conexao_nem_abriu(erro):
                # Não conectou: com certeza não chegou. Tenta de novo.
                print("TELEGRAM:", metodo, "não conectou — tentativa", numero + 1,
                      "—", _erro_telegram_curto(erro))
            else:
                # Caiu no meio: pode ter chegado.
                pode_ter_chegado = True
                print("TELEGRAM:", metodo, "conexão caiu — tentativa", numero + 1,
                      "—", _erro_telegram_curto(erro))
                if not repetir_se_caiu:
                    return TALVEZ, None

        except Exception as erro:
            # Erro que não é de conexão: também pode ter chegado.
            print("TELEGRAM:", metodo, "erro —", _erro_telegram_curto(erro))
            return TALVEZ, None

        if numero < tentativas - 1:
            time.sleep(espera)

    return (TALVEZ if pode_ter_chegado else FALHOU), None


def _enviar_telegram_texto_sync(mensagem, tentativas=3, chat_id=None,
                                repetir_se_caiu=False):
    """Manda o cartão de texto. Devolve ENVIADO, TALVEZ ou FALHOU.

    chat_id: grupo de destino. Sem ele, vai para o grupo principal
    (TELEGRAM_CHAT_ID). O grupo grátis passa o dele.
    repetir_se_caiu: ver _post_telegram (só o texto do cartão usa).
    """

    chat = chat_id or TELEGRAM_CHAT_ID

    if not TELEGRAM_BOT_TOKEN or not chat:
        return FALHOU

    estado, _ = _post_telegram(
        "sendMessage",
        tentativas=tentativas,
        repetir_se_caiu=repetir_se_caiu,
        json={
            "chat_id": chat,
            "text": mensagem,
            "parse_mode": "HTML",
        },
    )

    if estado == FALHOU:
        print("TELEGRAM: o texto do cartao nao foi entregue.")

    return estado


def _enviar_telegram_sticker_sync(caminho_imagem, chat_id=None):
    """Manda a imagem como STICKER (sem moldura, sem fundo branco).

    Devolve (estado, id_da_mensagem). O id serve para apagar o
    sticker se o texto do cartão com certeza não chegar.
    """

    chat = chat_id or TELEGRAM_CHAT_ID

    if not TELEGRAM_BOT_TOKEN or not chat:
        return FALHOU, None

    if not caminho_imagem or not os.path.isfile(caminho_imagem):
        return FALHOU, None

    try:
        with open(caminho_imagem, "rb") as arquivo_imagem:
            estado, dados = _post_telegram(
                "sendSticker",
                data={"chat_id": chat},
                files={"sticker": arquivo_imagem},
            )
    except Exception:
        return FALHOU, None

    id_msg = None
    if estado == ENVIADO and dados:
        try:
            id_msg = int(dados["result"]["message_id"])
        except Exception:
            id_msg = None

    return estado, id_msg


def _enviar_telegram_photo_sync(caminho_imagem, chat_id=None):
    """Reserva: só usado se o arquivo for rejeitado como
    sticker (ex: não bate com o tamanho/tipo exigido pelo
    Telegram). Melhor a imagem chegar com moldura do que não
    chegar de jeito nenhum.
    """

    chat = chat_id or TELEGRAM_CHAT_ID

    if not TELEGRAM_BOT_TOKEN or not chat:
        return False

    try:

        url = (
            "https://api.telegram.org/bot"
            + TELEGRAM_BOT_TOKEN
            + "/sendPhoto"
        )

        with open(caminho_imagem, "rb") as arquivo_imagem:

            resposta = requests.post(
                url,
                data={"chat_id": chat},
                files={"photo": arquivo_imagem},
                timeout=8,
            )

        return resposta.ok

    except Exception:

        return False


def _apagar_mensagem_telegram(id_mensagem, chat_id=None):
    """Apaga uma mensagem já enviada ao grupo.

    Usado só num caso: o sticker foi entregue mas o cartão de
    texto não. Melhor apagar a seta do que deixar o aluno
    olhando um PUT sem saber de qual par, nem a que horas
    entrar.
    """

    chat = chat_id or TELEGRAM_CHAT_ID

    if not TELEGRAM_BOT_TOKEN or not chat:
        return False

    if not isinstance(id_mensagem, int):
        return False

    try:
        requests.post(
            "https://api.telegram.org/bot"
            + TELEGRAM_BOT_TOKEN
            + "/deleteMessage",
            json={
                "chat_id": chat,
                "message_id": id_mensagem,
            },
            timeout=10,
        )
        print("TELEGRAM: sticker orfao apagado.")
        return True
    except Exception:
        return False


def _enviar_cartao_telegram_sync(caminho_imagem, caption, chat_id=None):
    """Ícone (sticker) primeiro, cartão de texto logo depois.

    A IMAGEM SÓ VAI UMA VEZ
    -----------------------
    Antes, quando o sticker demorava a ser confirmado, o robô
    mandava a mesma imagem de novo como foto — e o grupo via a
    seta duas vezes. Agora a foto só é usada quando o Telegram
    RECUSA o arquivo como sticker (erro 400), que é o único caso
    em que é certo que a imagem não apareceu.
    """

    id_sticker = None

    if caminho_imagem and os.path.isfile(caminho_imagem):

        estado, id_sticker = _enviar_telegram_sticker_sync(
            caminho_imagem, chat_id=chat_id
        )

        if estado == RECUSADO:
            _enviar_telegram_photo_sync(caminho_imagem, chat_id=chat_id)

    # caption None = SO O STICKER (resultado no VIP com
    # RESULTADO_POR_HORA ligado: o texto vem na imagem da hora).
    if caption is None:
        return

    # repetir_se_caiu: seta sem cartão não serve para o aluno; um
    # cartão repetido (raro) é o mal menor.
    estado_texto = _enviar_telegram_texto_sync(
        caption, chat_id=chat_id, repetir_se_caiu=True
    )

    # ÍCONE SEM CARTÃO NÃO SERVE PARA NADA — mas só apaga quando é
    # CERTO que o texto não chegou. Se a confirmação só atrasou, o
    # texto provavelmente está no grupo, e apagar o ícone deixaria
    # o cartão sem a imagem.
    # RECUSADO também: o Telegram rejeitou o texto (ex.: HTML
    # quebrado), então é certo que ele não está no grupo.
    if estado_texto in (FALHOU, RECUSADO) and id_sticker:
        _apagar_mensagem_telegram(id_sticker, chat_id=chat_id)


# Quantos cartoes podem estar esperando na fila.
#
# A fila tem uma vaga so, de proposito, para o icone e o texto
# nao chegarem trocados. O problema e quando o Telegram demora:
# os cartoes se empilham e o grupo recebe tudo junto, minutos
# depois, fora de hora.
#
# Com teto, cartao velho demais e descartado em vez de sair
# atrasado. Melhor nao mandar do que mandar uma entrada que ja
# passou da hora.
# Era 4. Com o grupo grátis, um sinal pode virar 3 cartões de uma
# vez (grupo pago + cabeçalho da lista + grupo grátis).
_FILA_TELEGRAM_MAXIMA = 7

_fila_telegram = 0
_lock_fila_telegram = threading.Lock()


def enviar_telegram_foto(caminho_imagem, caption, chat_id=None):
    """Dispara o envio (sticker + cartão) em segundo plano,
    sem travar a rota.
    """

    global _fila_telegram

    with _lock_fila_telegram:
        if _fila_telegram >= _FILA_TELEGRAM_MAXIMA:
            print(
                "TELEGRAM: fila cheia (",
                _fila_telegram,
                ") — cartao descartado para nao chegar atrasado.",
            )
            return False
        _fila_telegram += 1

    def _tarefa():
        global _fila_telegram
        try:
            _enviar_cartao_telegram_sync(caminho_imagem, caption, chat_id)
        finally:
            with _lock_fila_telegram:
                _fila_telegram -= 1

    # Devolve True se o cartão entrou na fila (False = descartado).
    # Quem chama pode ignorar; o mt4.py usa para saber se a
    # entrada foi mesmo ao grupo.
    try:
        _executor_telegram.submit(_tarefa)
        return True
    except Exception:
        with _lock_fila_telegram:
            _fila_telegram -= 1
        return False


# ============================================================
# GRUPO GRÁTIS — 3 LISTAS DE 5 SINAIS POR DIA
# ============================================================
#
# Um segundo grupo do Telegram, aberto, para atrair alunos.
# Ele NÃO tem robô próprio: recebe uma CÓPIA dos sinais do grupo
# pago, mas só os 5 primeiros de cada período:
#
#   LISTA DA MANHÃ  -> 5 sinais a partir das 09:00
#   LISTA DA TARDE  -> 5 sinais a partir das 15:00
#   LISTA DA NOITE  -> 5 sinais a partir das 20:00
#
# Cada sinal leva o resultado (WIN, WIN 1G, WIN 2G, LOSS ou
# EMPATE), com o mesmo sticker do grupo pago. Quando os 5
# resultados saem, vai um resumo da lista.
#
# Como é uma cópia, vale tudo o que vale no grupo pago: um par
# por vez, resultado na hora, sem cripto (se ela estiver fora).
#
# CONFIGURAÇÃO NO RENDER (Environment)
#
#   TELEGRAM_CHAT_ID_GRATIS  -> id do grupo grátis (ex.: -1001234567890)
#                               Sem ele, nada vai para o grupo grátis.
#   GRATIS_HORARIOS          -> horas de início (padrão "9,15,20")
#   GRATIS_POR_LISTA         -> sinais por lista (padrão 5)
#   GRATIS_JANELA_MIN        -> minutos para juntar os sinais da
#                               lista (padrão 90). Se em 1h30 não
#                               saírem 5, a lista fecha com os que
#                               saíram. (90 e não 60 por causa da
#                               pausa de 15 min depois de um LOSS.)
#
# O BOT precisa ser ADMINISTRADOR do grupo grátis, com permissão
# de enviar e apagar mensagens.

TELEGRAM_CHAT_ID_GRATIS = (os.getenv("TELEGRAM_CHAT_ID_GRATIS") or "").strip()

GRATIS_HORARIOS = sorted({
    int(h) for h in os.getenv("GRATIS_HORARIOS", "9,15,20").split(",")
    if h.strip().isdigit() and 0 <= int(h) <= 23
})

GRATIS_POR_LISTA = max(1, int(os.getenv("GRATIS_POR_LISTA", "5")))

GRATIS_JANELA_MIN = max(10, int(os.getenv("GRATIS_JANELA_MIN", "90")))

# Depois que a janela fecha, quanto esperar por um resultado que
# não veio antes de mandar o resumo assim mesmo.
GRATIS_ESPERA_RESUMO = 600

_gratis = {}
_gratis_lock = threading.Lock()

# ------------------------------------------------------------
# A LISTA FICA NO BANCO (18/12/2026)
# ------------------------------------------------------------
# Antes a lista vivia só na memória. Cada reinício do Render no meio
# de uma lista zerava a conta: o grupo grátis ganhava o título
# "LISTA DA MANHÃ" de novo e mais 5 sinais, e os resultados dos
# sinais de antes do reinício não saíam.
#
# Agora cada mudança na lista é gravada na tabela gratis_listas, e
# depois de um reinício a lista é lida de volta na primeira vez que
# for usada. Tudo com _gratis_lock na mão (o banco depois: sempre
# nesta ordem, para não travar). Se o banco falhar, segue como antes,
# só na memória.

_gratis_carregado = False


def _gratis_para_texto(lista):
    return json.dumps({
        "inicio": int(lista["inicio"]),
        "hora": int(lista["hora"]),
        "sinais": [list(s) for s in lista["sinais"]],
        "resultados": [[list(k), [v[0], int(v[1] or 0)]] for k, v in lista["resultados"].items()],
        "resumo": bool(lista["resumo"]),
    })


def _gratis_de_texto(texto):
    d = json.loads(texto)
    return {
        "inicio": int(d["inicio"]),
        "hora": int(d["hora"]),
        "sinais": [(str(p), int(e), str(s)) for p, e, s in d.get("sinais", [])],
        "resultados": {
            (str(k[0]), int(k[1]), str(k[2])): (v[0], int(v[1] or 0))
            for k, v in d.get("resultados", [])
        },
        "resumo": bool(d.get("resumo")),
    }


def _gratis_carregar():
    """Lê do banco as listas dos últimos 2 dias. Chamar com _gratis_lock."""

    global _gratis_carregado

    if _gratis_carregado or not _DB_PRONTO:
        return

    try:
        limite = int(time.time()) - 2 * 86400
        with _db_lock:
            conexao = _conectar_db()
            linhas = conexao.execute(
                "SELECT chave, dados FROM gratis_listas WHERE atualizado_em >= ?",
                (limite,),
            ).fetchall()
            conexao.close()
    except Exception as erro:
        print("GRATIS: listas não lidas do banco —", str(erro)[:120])
        return

    _gratis_carregado = True

    for linha in linhas:
        try:
            _gratis.setdefault(str(linha["chave"]), _gratis_de_texto(linha["dados"]))
        except Exception:
            continue


def _gratis_salvar(chave_j):
    """Grava a lista no banco. Chamar com _gratis_lock."""

    lista = _gratis.get(chave_j)

    if lista is None or not _DB_PRONTO:
        return

    try:
        texto = _gratis_para_texto(lista)
        with _db_lock:
            conexao = _conectar_db()
            conexao.execute(
                "INSERT OR REPLACE INTO gratis_listas (chave, dados, atualizado_em) "
                "VALUES (?, ?, ?)",
                (str(chave_j), texto, int(time.time())),
            )
            conexao.commit()
            conexao.close()
    except Exception as erro:
        print("GRATIS: lista não salva no banco —", str(erro)[:120])


def _nome_lista(hora):
    if hora < 12:
        return "DA MANHÃ"
    if hora < 18:
        return "DA TARDE"
    return "DA NOITE"


def _janela_gratis_atual(agora=None):
    """(chave, inicio_ts, hora) da lista aberta agora, ou None."""

    if not TELEGRAM_CHAT_ID_GRATIS:
        return None

    agora_ts = time.time() if agora is None else agora
    agora_dt = datetime.fromtimestamp(agora_ts, tz=FUSO_BR)

    for hora in GRATIS_HORARIOS:
        inicio = agora_dt.replace(hour=hora, minute=0, second=0, microsecond=0)
        passou = agora_ts - inicio.timestamp()
        if 0 <= passou < GRATIS_JANELA_MIN * 60:
            chave = inicio.date().isoformat() + "|" + f"{hora:02d}"
            return chave, int(inicio.timestamp()), hora

    return None


def gratis_ao_enviar_sinal(par, analise):
    """Chamado logo depois que um sinal vai ao grupo pago."""

    # Se o 1º sinal da lista sair antes da volta do worker, o aviso
    # animado vai na frente dele (a fila do Telegram é uma só).
    try:
        gratis_aviso_inicio()
    except Exception:
        pass

    janela = _janela_gratis_atual()

    if not janela:
        return

    chave_j, inicio_ts, hora = janela

    try:
        chave_s = (str(par), int(analise.get("entrada_em")), str(analise.get("sinal")))
    except Exception:
        return

    with _gratis_lock:

        _gratis_carregar()

        lista = _gratis.setdefault(chave_j, {
            "inicio": inicio_ts,
            "hora": hora,
            "sinais": [],
            "resultados": {},
            "resumo": False,
        })

        if chave_s in lista["sinais"]:
            return

        if len(lista["sinais"]) >= GRATIS_POR_LISTA:
            return

        lista["sinais"].append(chave_s)
        numero = len(lista["sinais"])
        _gratis_salvar(chave_j)

    nome = _nome_lista(hora)
    dia = datetime.fromtimestamp(inicio_ts, tz=FUSO_BR).strftime("%d/%m")

    if numero == 1:
        enviar_telegram_foto(
            None,
            f"📋 <b>LISTA {nome}</b> · {dia}\n"
            "────────────\n"
            f"🎁 {GRATIS_POR_LISTA} sinais grátis a partir das {hora:02d}:00\n"
            "⏱ Duração M1 · Martingale até G2 (opcional)\n"
            "📌 Cada sinal chega com o horário de entrada, e o\n"
            "resultado sai logo depois.\n\n"
            "⚠️ <i>Alerta técnico e educacional.</i>",
            chat_id=TELEGRAM_CHAT_ID_GRATIS,
        )

    caption = (
        montar_caption_sinal(par, analise)
        + f"\n\n🎁 Lista {nome.lower()} · sinal {numero} de {GRATIS_POR_LISTA}"
    )

    enviar_telegram_foto(
        escolher_imagem_sinal(analise.get("sinal")),
        caption,
        chat_id=TELEGRAM_CHAT_ID_GRATIS,
    )


def gratis_copiar_sinal_mt4(par, entrada_em, sinal, caption, imagem):
    """Sinal do MT4 no grupo grátis, DENTRO das listas de 5.

    Mesma regra do robô: só entra se tem lista aberta agora e ela
    ainda não encheu. Devolve True se o cartão foi para a fila.
    """

    if not TELEGRAM_CHAT_ID_GRATIS:
        return False

    try:
        gratis_aviso_inicio()
    except Exception:
        pass

    janela = _janela_gratis_atual()

    if not janela:
        return False

    chave_j, inicio_ts, hora = janela
    chave_s = (str(par), int(entrada_em), str(sinal))

    with _gratis_lock:

        _gratis_carregar()

        lista = _gratis.setdefault(chave_j, {
            "inicio": inicio_ts,
            "hora": hora,
            "sinais": [],
            "resultados": {},
            "resumo": False,
        })

        if chave_s in lista["sinais"] or len(lista["sinais"]) >= GRATIS_POR_LISTA:
            return False

        lista["sinais"].append(chave_s)
        numero = len(lista["sinais"])
        _gratis_salvar(chave_j)

    nome = _nome_lista(hora)
    dia = datetime.fromtimestamp(inicio_ts, tz=FUSO_BR).strftime("%d/%m")

    if numero == 1:
        enviar_telegram_foto(
            None,
            f"📋 <b>LISTA {nome}</b> · {dia}\n"
            "────────────\n"
            f"🎁 {GRATIS_POR_LISTA} sinais grátis a partir das {hora:02d}:00\n"
            "⏱ Martingale até G2 (opcional)\n"
            "📌 Cada sinal chega com o horário de entrada, e o\n"
            "resultado sai logo depois.\n\n"
            "⚠️ <i>Alerta técnico e educacional.</i>",
            chat_id=TELEGRAM_CHAT_ID_GRATIS,
        )

    foi = enviar_telegram_foto(
        imagem,
        caption + f"\n\n🎁 Lista {nome.lower()} · sinal {numero} de {GRATIS_POR_LISTA}",
        chat_id=TELEGRAM_CHAT_ID_GRATIS,
    )

    if not foi:
        # Não chegou: devolve a vaga para a lista não ficar com buraco.
        with _gratis_lock:
            try:
                lista["sinais"].remove(chave_s)
            except ValueError:
                pass
            _gratis_salvar(chave_j)

    return bool(foi)


def gratis_ao_enviar_resultado(par, entrada_em, sinal, final, etapa, imagem, caption):
    """Chamado logo depois que um resultado vai ao grupo pago."""

    if not TELEGRAM_CHAT_ID_GRATIS:
        return

    chave_s = (str(par), int(entrada_em), str(sinal))
    alvo = None

    with _gratis_lock:
        _gratis_carregar()
        for chave_j, lista in _gratis.items():
            if chave_s in lista["sinais"] and chave_s not in lista["resultados"]:
                lista["resultados"][chave_s] = (final, int(etapa or 0))
                alvo = chave_j
                _gratis_salvar(chave_j)
                break

    if not alvo:
        return

    enviar_telegram_foto(imagem, caption, chat_id=TELEGRAM_CHAT_ID_GRATIS)

    _gratis_talvez_resumo(alvo)


def _gratis_talvez_resumo(chave_j):
    """Manda o resumo da lista quando ela terminou."""

    agora = time.time()

    with _gratis_lock:

        _gratis_carregar()

        lista = _gratis.get(chave_j)

        if not lista or lista["resumo"] or not lista["sinais"]:
            return

        enviados = len(lista["sinais"])
        prontos = len(lista["resultados"])
        fim_janela = lista["inicio"] + GRATIS_JANELA_MIN * 60

        completa = enviados >= GRATIS_POR_LISTA and prontos >= enviados
        janela_fechou = agora >= fim_janela and prontos >= enviados
        desistiu = agora >= fim_janela + GRATIS_ESPERA_RESUMO

        if not (completa or janela_fechou or desistiu):
            return

        lista["resumo"] = True
        _gratis_salvar(chave_j)
        sinais = list(lista["sinais"])
        resultados = dict(lista["resultados"])
        hora = lista["hora"]
        inicio = lista["inicio"]

    linhas = []
    wins = losses = 0

    for par, entrada, sinal in sinais:

        final, etapa = resultados.get((par, entrada, sinal), (None, 0))
        hora_txt = datetime.fromtimestamp(entrada, tz=FUSO_BR).strftime("%H:%M")

        if final == "WIN":
            marca = "✅" + (f" G{etapa}" if etapa else "")
            wins += 1
        elif final == "LOSS":
            marca = "❌"
            losses += 1
        elif final == "EMPATE":
            marca = "⚪ empate"
        else:
            marca = "⏳ sem resultado"

        linhas.append(f"{hora_txt}  {nome_bonito(par)}  {sinal}  {marca}")

    dia = datetime.fromtimestamp(inicio, tz=FUSO_BR).strftime("%d/%m")

    texto = (
        f"📊 <b>RESULTADO DA LISTA {_nome_lista(hora)}</b> · {dia}\n"
        "────────────\n"
        + "\n".join(linhas)
        + "\n────────────\n"
        + f"✅ Wins: {wins}   ❌ Losses: {losses}\n\n"
        "<i>Resultado com gale, do jeito que saiu aqui no grupo. "
        "Não é garantia de resultado futuro.</i>"
    )

    enviar_telegram_foto(None, texto, chat_id=TELEGRAM_CHAT_ID_GRATIS)


def gratis_fechar_listas():
    """Chamado pelo worker: fecha listas que acabaram e limpa as velhas."""

    if not TELEGRAM_CHAT_ID_GRATIS:
        return

    with _gratis_lock:
        _gratis_carregar()
        chaves = list(_gratis.keys())

    for chave in chaves:
        _gratis_talvez_resumo(chave)

    limite = time.time() - 2 * 86400
    with _gratis_lock:
        for chave in [c for c, l in _gratis.items() if l["inicio"] < limite]:
            _gratis.pop(chave, None)

    # Limpa do banco as listas velhas (uma linha por lista, é pouco).
    if _DB_PRONTO:
        try:
            with _db_lock:
                conexao = _conectar_db()
                conexao.execute(
                    "DELETE FROM gratis_listas WHERE atualizado_em < ?",
                    (int(limite),),
                )
                conexao.commit()
                conexao.close()
        except Exception:
            pass


# ------------------------------------------------------------
# AVISOS ANIMADOS DAS LISTAS DO GRUPO GRÁTIS
# ------------------------------------------------------------
# Cada lista (09:00, 15:00, 20:00) tem DOIS avisos com vídeo
# curto (aparece como GIF no Telegram):
#
#   1) 15 MIN ANTES (08:45, 14:45, 19:45) — amarelo, "FALTAM 15
#      MINUTOS!", para o aluno abrir a corretora a tempo.
#   2) NA HORA (09:00, 15:00, 20:00) — azul/verde, "COMEÇOU
#      AGORA!", antes do primeiro sinal da lista.
#
# Cada aviso sai UMA vez: a marca fica no banco (a mesma tabela
# do relatório da sessão), então reiniciar o Render não repete.
#
# Se o servidor estava fora do ar na hora, só manda se ainda
# estiver nos primeiros GRATIS_AVISO_MIN minutos. Aviso atrasado
# só confunde.
#
# Arquivos na raiz, ao lado das imagens .webp:
#   aviso_pre_manha.mp4    aviso_lista_manha.mp4   (lista das 09:00)
#   aviso_pre_tarde.mp4    aviso_lista_tarde.mp4   (lista das 15:00)
#   aviso_pre_noite.mp4    aviso_lista_noite.mp4   (lista das 20:00)
# Sem o arquivo, vai só o texto. Os vídeos "pre" dizem "FALTAM 15
# MINUTOS" — se GRATIS_PRE_AVISO_MIN for outro número, o aviso
# antes vai só em texto (para não mostrar o número errado).
#
# CONFIGURAÇÃO NO RENDER (Environment)
#   GRATIS_AVISO          -> "0" desliga OS DOIS avisos (padrão ligado)
#   GRATIS_PRE_AVISO_MIN  -> minutos antes da lista (padrão 15;
#                            "0" desliga só o aviso de antes)
#   GRATIS_AVISO_MIN      -> minutos de tolerância (padrão 5)

GRATIS_AVISO = os.getenv("GRATIS_AVISO", "1").strip() != "0"
GRATIS_AVISO_MIN = max(1, int(os.getenv("GRATIS_AVISO_MIN", "5")))
GRATIS_PRE_AVISO_MIN = max(0, int(os.getenv("GRATIS_PRE_AVISO_MIN", "15")))

# Reserva para quando o banco não estiver pronto.
_gratis_avisos_memoria = set()


def _arquivo_aviso_lista(hora, tipo="lista"):
    """tipo "lista" (na hora) ou "pre" (15 min antes)."""
    if hora < 12:
        nome = "manha"
    elif hora < 18:
        nome = "tarde"
    else:
        nome = "noite"
    return os.path.join(DIRETORIO_APP, f"aviso_{tipo}_{nome}.mp4")


def _enviar_aviso_lista_sync(caminho, legenda):
    """Manda o vídeo do aviso. Se o vídeo falhar, manda só o texto."""

    if caminho and os.path.isfile(caminho):
        try:
            with open(caminho, "rb") as arquivo:
                estado, _ = _post_telegram(
                    "sendAnimation",
                    data={
                        "chat_id": TELEGRAM_CHAT_ID_GRATIS,
                        "caption": legenda,
                        "parse_mode": "HTML",
                        "width": 720,
                        "height": 720,
                    },
                    files={
                        "animation": (
                            os.path.basename(caminho), arquivo, "video/mp4"
                        )
                    },
                )
            # TALVEZ = pode ter chegado. Mandar o texto também
            # arriscaria aviso duplicado no grupo.
            if estado in (ENVIADO, TALVEZ):
                return
        except Exception:
            pass

    _enviar_telegram_texto_sync(legenda, chat_id=TELEGRAM_CHAT_ID_GRATIS)


def _marcar_aviso_lista(chave):
    """True só na primeira vez que este aviso aparece."""

    if _DB_PRONTO:
        return _marcar_relatorio_enviado("aviso_gratis|" + chave)

    with _gratis_lock:
        if chave in _gratis_avisos_memoria:
            return False
        _gratis_avisos_memoria.add(chave)
        if len(_gratis_avisos_memoria) > 60:
            _gratis_avisos_memoria.clear()
            _gratis_avisos_memoria.add(chave)
        return True


def gratis_aviso_inicio():
    """Chamado pelo worker: manda os avisos de antes e da hora da lista."""

    if not TELEGRAM_CHAT_ID_GRATIS or not TELEGRAM_BOT_TOKEN or not GRATIS_AVISO:
        return

    agora_ts = time.time()
    agora_dt = datetime.fromtimestamp(agora_ts, tz=FUSO_BR)

    for hora in GRATIS_HORARIOS:

        # Hoje e amanhã: o aviso de antes de uma lista à meia-noite
        # cairia no dia anterior.
        for dias in (0, 1):

            inicio = (agora_dt + timedelta(days=dias)).replace(
                hour=hora, minute=0, second=0, microsecond=0
            )
            chave = inicio.date().isoformat() + "|" + f"{hora:02d}"
            nome = _nome_lista(hora)

            avisos = []

            if GRATIS_PRE_AVISO_MIN:
                avisos.append((
                    "pre|" + chave,
                    inicio.timestamp() - GRATIS_PRE_AVISO_MIN * 60,
                    _arquivo_aviso_lista(hora, "pre")
                    if GRATIS_PRE_AVISO_MIN == 15 else None,
                    f"⏰ <b>FALTAM {GRATIS_PRE_AVISO_MIN} MINUTOS!</b>\n"
                    f"📋 A lista {nome.lower()} começa às {hora:02d}:00\n"
                    "📲 Abra a corretora e fique pronto!",
                ))

            avisos.append((
                chave,
                inicio.timestamp(),
                _arquivo_aviso_lista(hora, "lista"),
                f"🔔 <b>A LISTA {nome} COMEÇOU!</b>\n"
                f"🎁 {GRATIS_POR_LISTA} sinais grátis a partir de agora · M1\n"
                "👀 Fique atento e deixe a corretora aberta!",
            ))

            for marca, quando, caminho, legenda in avisos:

                passou = agora_ts - quando

                if not (0 <= passou < GRATIS_AVISO_MIN * 60):
                    continue

                # Marca ANTES de enviar, igual ao relatório: nunca duas vezes.
                if not _marcar_aviso_lista(marca):
                    continue

                try:
                    _executor_telegram.submit(_enviar_aviso_lista_sync, caminho, legenda)
                    print("GRATIS: aviso", marca, "enviado.")
                except Exception:
                    pass


# ------------------------------------------------------------
# NOME BONITO NA TELA
# ------------------------------------------------------------
# O robô precisa do nome TÉCNICO para falar com a corretora
# (XRPUSD), mas o aluno não conhece esse código. Ele conhece
# "Ripple".
#
# Este dicionário traduz só na hora de MOSTRAR. A busca, o
# banco e a conferência de resultado continuam usando o nome
# técnico — trocar isso quebraria o histórico inteiro.
#
# Par que não estiver aqui aparece como está, sem tradução.
NOMES_BONITOS = {
    "BTCUSD": "Bitcoin",
    "ETHUSD": "Ethereum",
    "XRPUSD": "Ripple",
    "TRXUSD": "Tron",
    "BCHUSD": "Bitcoin Cash",
    "ETCUSD": "Ethereum Classic",
    "XLMUSD": "Stellar",
    "LTCUSD": "Litecoin",
    "ZECUSD": "ZCash",
}


def nome_bonito(par):
    """Nome como o aluno conhece. Só para exibição."""
    return NOMES_BONITOS.get(str(par).upper(), par)


def _mercado_do_par(par):
    """Etiqueta que aparece no cartão do Telegram.

    A lista continua se chamando PARES_ACOES por dentro, mas o
    conteúdo dela virou cripto. O aluno não pode ver "Mercado
    AÇÕES" num sinal de Bitcoin.
    """

    if par.endswith("-OTC"):
        return "OTC"

    if par in PARES_ACOES:
        return "CRIPTO"

    return "FOREX"


# ------------------------------------------------------------
# LEITURA DO GRÁFICO NO CARTÃO (CT / CS / RV)
# ------------------------------------------------------------
# 18/12/2026, pedido do dono: uma linha no cartão do sinal dizendo
# como o gráfico está. Mesmas regras do teste\regimes.py e do bloco
# "LEITURA DO GRÁFICO" do painel do site:
#   RV reversão     preço a 2,5 ATR da EMA21, ou RSI >= 78 / <= 22
#   CS consolidação eficiência(20) < 0.25 e faixa de 20 velas <= 6 ATR
#   CT continuação  eficiência >= 0.35, EMA21 x EMA50 e EMA21 inclinada
#   senão           sem padrão claro
# SÓ INFORMAÇÃO: no teste de 5 dias (93 mil minutos), usar isto como
# filtro não aumentou o acerto. Não muda o sinal, só o texto.
# Para tirar a linha: LEITURA_GRAFICO_CARTAO=0 no Render.

LEITURA_GRAFICO_CARTAO = os.getenv("LEITURA_GRAFICO_CARTAO", "1").strip() != "0"


def _rg_ema_serie(valores, n):
    k = 2 / (n + 1)
    e = valores[0]
    serie = [e]
    for v in valores[1:]:
        e = v * k + e * (1 - k)
        serie.append(e)
    return serie


def _rg_atr(velas, n=14):
    soma = 0.0
    for i in range(len(velas) - n, len(velas)):
        v, ant = velas[i], velas[i - 1]
        soma += max(v["high"] - v["low"],
                    abs(v["high"] - ant["close"]),
                    abs(v["low"] - ant["close"]))
    return soma / n


def _rg_rsi(fech, n=14):
    ganhos = perdas = 0.0
    for i in range(len(fech) - n, len(fech)):
        d = fech[i] - fech[i - 1]
        if d > 0:
            ganhos += d
        else:
            perdas -= d
    if perdas == 0:
        return 100.0
    return 100 - 100 / (1 + ganhos / perdas)


def _rg_eficiencia(fech, n=20):
    caminho = sum(abs(fech[i] - fech[i - 1]) for i in range(len(fech) - n, len(fech)))
    if caminho == 0:
        return 0.0
    return abs(fech[-1] - fech[-1 - n]) / caminho


def detectar_regime_grafico(velas):
    """velas: só velas FECHADAS (a última é a mais nova).

    Devolve {"regime": CONTINUACAO/CONSOLIDADO/REVERSAO/NEUTRO, ...}.
    """

    if len(velas) < 55:
        return {"regime": "NEUTRO"}

    fech = [float(v["close"]) for v in velas]
    atr = _rg_atr(velas)

    if atr <= 0:
        return {"regime": "NEUTRO"}

    e21s = _rg_ema_serie(fech, 21)
    e21 = e21s[-1]
    e50 = _rg_ema_serie(fech, 50)[-1]
    inclinacao = (e21s[-1] - e21s[-6]) / atr
    er = _rg_eficiencia(fech, 20)
    rsi = _rg_rsi(fech)
    janela = velas[-20:]
    topo = max(v["high"] for v in janela)
    fundo = min(v["low"] for v in janela)
    faixa = topo - fundo
    dist = (fech[-1] - e21) / atr

    if abs(dist) >= 2.5 or rsi >= 78 or rsi <= 22:
        lado = "ALTA" if (dist > 0 or rsi >= 78) else "BAIXA"
        return {"regime": "REVERSAO", "lado": lado}

    if er < 0.25 and faixa <= 6.0 * atr:
        pos = (fech[-1] - fundo) / faixa if faixa > 0 else 0.5
        lugar = "TOPO" if pos >= 0.85 else ("FUNDO" if pos <= 0.15 else "MEIO")
        return {"regime": "CONSOLIDADO", "lugar": lugar}

    if er >= 0.35 and e21 > e50 and inclinacao > 0.2:
        return {"regime": "CONTINUACAO", "lado": "ALTA"}

    if er >= 0.35 and e21 < e50 and inclinacao < -0.2:
        return {"regime": "CONTINUACAO", "lado": "BAIXA"}

    return {"regime": "NEUTRO"}


def texto_leitura_grafico(velas):
    """Linha curta para o cartão. Em qualquer erro devolve None
    (o cartão sai sem a linha, nunca deixa de sair)."""

    try:
        r = detectar_regime_grafico(velas)
    except Exception:
        return None

    regime = r.get("regime")

    if regime == "CONTINUACAO":
        return "CT · continuação de " + ("alta" if r.get("lado") == "ALTA" else "baixa")

    if regime == "CONSOLIDADO":
        lugar = {"TOPO": "no topo", "FUNDO": "no fundo"}.get(r.get("lugar"), "no meio")
        return "CS · consolidação, " + lugar + " da faixa"

    if regime == "REVERSAO":
        return "RV · reversão, esticado para " + ("cima" if r.get("lado") == "ALTA" else "baixo")

    return "— sem padrão claro"


def montar_caption_sinal(par, analise):
    """Cartão de sinal: mercado, entrada, duração, tendência,
    força (em bolinhas), RSI e leitura do gráfico (CT/CS/RV).
    """

    sinal = analise.get("sinal")

    emoji_titulo = "🟢" if sinal == "CALL" else "🔴"
    titulo = f"{sinal} CONFIRMADO"

    confianca = analise.get("confianca") or 0
    # int(x + 0.5), não round(): o round() do Python arredonda
    # 2.5 para 2 e 4.5 para 4 (regra do banqueiro), o que fazia
    # forças diferentes desenharem a mesma barra.
    preenchidas = max(0, min(5, int((confianca / 8) * 5 + 0.5)))
    forca_bolinhas = ("●" * preenchidas) + ("○" * (5 - preenchidas))

    rsi = analise.get("rsi")
    rsi_texto = str(rsi) if rsi is not None else "--"

    leitura = analise.get("leitura_grafico") if LEITURA_GRAFICO_CARTAO else None
    linha_leitura = f"📊 Gráfico  {leitura}\n" if leitura else ""

    return (
        f"{emoji_titulo} <b>{titulo}</b> · {nome_bonito(par)}\n"
        "────────────\n"
        f"🏛 Mercado  {_mercado_do_par(par)}\n"
        f"⏰ Entrada  {analise.get('entrada', '--:--')}\n"
        f"⏱ Duração  M1\n\n"
        f"📈 Tendência  {analise.get('tendencia')}\n"
        f"⭐ Força  {forca_bolinhas} {confianca}\n"
        f"🩸 RSI  {rsi_texto}\n"
        f"{linha_leitura}\n"
        "🔁 Martingale: até G2 (opcional)\n"
        "⚠️ <i>Alerta técnico e educacional.</i>"
    )


# ------------------------------------------------------------
# ESPERA ENTRE SINAIS
# ------------------------------------------------------------
# Sem isto, todo par com sinal confirmado ia para o grupo na
# hora. Como o robô olha 5 pares por vez, saíam 4 ou 5 sinais
# quase juntos — o aluno não conseguia acompanhar nenhum.
#
# Com 3 minutos de espera, só o primeiro passa. Os outros são
# descartados; se ainda forem bons, aparecem na próxima volta.
#
# 16/11/2026: padrão 300 s (pedido do Daniel). No máximo 1 sinal a
# cada 5 minutos no grupo, mesmo quando o anterior deu WIN direto
# e liberou a trava cedo. Menos sinais = menos dinheiro em risco.

TELEGRAM_ESPERA_ENTRE_ENTRADAS = int(
    os.getenv("TELEGRAM_ESPERA_ENTRE_ENTRADAS", "180")
)

_ultima_entrada_enviada = 0
_lock_espera_entrada = threading.Lock()

# RESPIRO DEPOIS DO RESULTADO
# Sinal novo não sai colado no resultado do anterior: espera pelo
# menos estes segundos depois que o resultado foi anunciado. Assim
# o aluno não recebe dois stickers juntos (o WIN/LOSS e o sinal
# novo) e não confunde as operações.
TELEGRAM_RESPIRO_RESULTADO = max(0, int(os.getenv("TELEGRAM_RESPIRO_RESULTADO", "30")))
_ultimo_resultado_em = 0

# ------------------------------------------------------------
# UMA OPERAÇÃO POR VEZ
# ------------------------------------------------------------
# Só a espera de 3 minutos não bastava. A sequência do gale
# leva 3 minutos para resolver (entrada + G1 + G2), então um
# sinal novo chegava BEM NO MEIO da anterior. O aluno via duas
# operações misturadas e não sabia qual estava acompanhando.
#
# Agora o robô segura o próximo sinal até o resultado da
# sequência aberta ser anunciado. Uma operação por vez, do
# começo ao fim.
#
# O tempo máximo é uma válvula de segurança: se o resultado
# não chegar (mercado fechou, conexão caiu), a trava solta
# sozinha em vez de deixar o grupo mudo para sempre.

# 600s eram 10 minutos de grupo mudo quando algo dava errado.
#
# A operacao inteira leva no maximo 4 minutos: vela de entrada,
# G1, G2, mais folga para conferir. Passou de 5 minutos, o
# resultado nao vem mais mesmo — nao adianta segurar o grupo.
#
# Com 300s o aluno espera metade do tempo no pior caso, e o
# caminho normal (entrada, resultado, proxima) nao muda em nada.

SEQUENCIA_TEMPO_MAXIMO = int(
    os.getenv("SEQUENCIA_TEMPO_MAXIMO", "300")
)

_sequencia_aberta = None

# Folga depois que a vela do G2 fecha. Passou disso sem resultado,
# a trava solta para o grupo não ficar mudo.
SEQUENCIA_FOLGA = int(os.getenv("SEQUENCIA_FOLGA", "90"))


# ------------------------------------------------------------
# QUEM PODE MANDAR SINAL PARA O GRUPO: SÓ O WORKER
# ------------------------------------------------------------
# A rota /candles é usada por DOIS lados: pelo worker (o robô do
# grupo) e pelas páginas do site, toda vez que um aluno abre um
# painel. Antes, QUALQUER uma dessas chamadas podia mandar sinal
# para o Telegram.
#
# Por isso o grupo recebia:
#   - sinal de CRIPTO, mesmo com a cripto tirada do Telegram —
#     bastava um aluno abrir a página de cripto;
#   - sinal de FOREX às 18h, misturado com o OTC — bastava um
#     aluno abrir a página de mercado aberto.
#
# Agora só o worker manda. Ele marca a própria thread antes de
# chamar a rota, e a rota confere essa marca.
_contexto_tg = threading.local()


def _chamada_do_worker():
    return bool(getattr(_contexto_tg, "worker", False))


def _worker_da_geracao_atual():
    """False se esta thread é de um worker VELHO (tinha travado e
    um novo assumiu). Worker velho não fala mais no grupo — era um
    jeito de o mesmo sinal sair duas vezes."""
    geracao = getattr(_contexto_tg, "geracao", None)
    if geracao is None:
        return True
    return geracao == _WORKER_GERACAO


# ------------------------------------------------------------
# AQUECIMENTO DEPOIS DE LIGAR
# ------------------------------------------------------------
# No plano pago, quando um app.py novo sobe, o Render liga a
# versão NOVA antes de desligar a ANTIGA. Por um ou dois minutos
# as duas rodam juntas — cada uma com o seu worker, a sua trava e
# o seu banco. Em 02/11, às 13:32, foi exatamente isso: uma mandou
# a entrada das 13:33, a outra a das 13:34, e o grupo viu o WIN da
# 13:33 logo embaixo do sinal da 13:34.
#
# Agora o processo novo espera 3 minutos antes de mandar o
# primeiro sinal. Até lá a versão antiga já foi desligada.
# Ele analisa e grava normalmente; só não fala no grupo.
TELEGRAM_AQUECIMENTO = int(os.getenv("TELEGRAM_AQUECIMENTO", "180"))
_LIGADO_EM = time.time()


def _aquecido():
    return time.time() - _LIGADO_EM >= TELEGRAM_AQUECIMENTO


def _entrada_da_tempo(entrada_em):
    """A entrada ainda está no futuro, com tempo de o aluno ver?"""
    try:
        return int(entrada_em) - time.time() >= 10
    except Exception:
        return False


# ------------------------------------------------------------
# ANTI-LOSS (PROTEÇÃO DO DIA)
# ------------------------------------------------------------
# Só conta o LOSS FINAL: perdeu a entrada, o G1 e o G2 de um sinal
# que foi MESMO para o grupo. Quem decide é o banco (resultado_final
# + avisado_tg), então reiniciar o robô não zera a proteção.
#
#   PAUSA: depois de 1 LOSS final, o robô fica calado por
#          ANTI_LOSS_PAUSA_MIN minutos (padrão 5), contados a
#          partir do fim da sequência que perdeu. Sem aviso.
#   PAUSA DE 3 LOSS: no 3º, 6º, 9º... LOSS final do dia a pausa é de
#          5, depois 10, depois 20 minutos, e volta para 5 (roda sem
#          parar; à meia-noite recomeça do 5). Ideia do dono, 29/12/2026.
#          O grupo recebe um aviso com a hora em que os sinais voltam.
#          Para trocar os minutos: ANTI_LOSS_PAUSAS=5,10,20 no Render.
#          Depois volta normal. A cada quantos LOSS: ANTI_LOSS_A_CADA
#          (padrão 3). Para desligar: ANTI_LOSS_A_CADA=0.
#   STOP:  DESLIGADO (padrão 0). Se um dia quiser de volta, coloque
#          ANTI_LOSS_STOP_DIA=3 no Render: com 3 LOSS finais no dia o
#          robô para até meia-noite (Brasília) e avisa o grupo uma vez.
#          Com o stop ligado o grupo grátis também fica sem sinal,
#          porque ele só copia os sinais do grupo pago.
#
# Para desligar a pausa: ANTI_LOSS_PAUSA_MIN=0 no Render.

ANTI_LOSS_PAUSA_MIN = int(os.getenv("ANTI_LOSS_PAUSA_MIN", "5"))
ANTI_LOSS_A_CADA = int(os.getenv("ANTI_LOSS_A_CADA", "3"))
ANTI_LOSS_PAUSAS = [
    int(m) for m in os.getenv("ANTI_LOSS_PAUSAS", "5,10,20").split(",")
    if m.strip().isdigit() and int(m) > 0
]
ANTI_LOSS_STOP_DIA = int(os.getenv("ANTI_LOSS_STOP_DIA", "0"))

_anti_loss_pausa_avisada = 0

_anti_loss_avisado_dia = ""


def anti_loss_estado():
    """Diz se o robô deve ficar calado agora.

    Devolve {"bloqueado", "motivo" ("PAUSA"/"PAUSA3"/"STOP"/None), "ate"
    (timestamp), "loss_hoje", "ultimo_loss"}. Em qualquer erro, libera
    (nunca trava o grupo por defeito).
    """

    livre = {"bloqueado": False, "motivo": None, "ate": 0, "loss_hoje": 0, "ultimo_loss": 0}

    tem_grande = ANTI_LOSS_A_CADA > 0 and bool(ANTI_LOSS_PAUSAS)

    if (ANTI_LOSS_PAUSA_MIN <= 0 and ANTI_LOSS_STOP_DIA <= 0 and not tem_grande) or not _DB_PRONTO:
        return livre

    agora = datetime.now(FUSO_BR)
    inicio_dia = int(
        agora.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    )

    # Conta o LOSS final do robô E o do MT4 (só o que foi ao grupo do
    # robô). "fim" = quando a sequência (entrada + G1 + G2) acabou.
    consulta_com_mt4 = """
        SELECT entrada_em, entrada_em + ? AS fim FROM historico_sinais
         WHERE avisado_tg = 1
           AND resultado_final = 'LOSS'
           AND entrada_em >= ?
        UNION ALL
        SELECT entrada_em, entrada_em + 3 * COALESCE(duracao, 60) AS fim FROM mt4_sinais
         WHERE avisado = 1
           AND no_grupo_robo = 1
           AND resultado_final = 'LOSS'
           AND entrada_em >= ?
      ORDER BY fim DESC
    """
    consulta_so_robo = """
        SELECT entrada_em, entrada_em + ? AS fim FROM historico_sinais
         WHERE avisado_tg = 1
           AND resultado_final = 'LOSS'
           AND entrada_em >= ?
      ORDER BY fim DESC
    """

    try:
        with _db_lock:
            conexao = _conectar_db()
            try:
                linhas = conexao.execute(
                    consulta_com_mt4, (3 * TIMEFRAME, inicio_dia, inicio_dia)
                ).fetchall()
            except Exception:
                # Tabela do MT4 faltando: segue só com o robô.
                linhas = conexao.execute(
                    consulta_so_robo, (3 * TIMEFRAME, inicio_dia)
                ).fetchall()
            conexao.close()
    except Exception:
        return livre

    n = len(linhas)

    if not n:
        return livre

    livre["loss_hoje"] = n

    if ANTI_LOSS_STOP_DIA > 0 and n >= ANTI_LOSS_STOP_DIA:
        livre.update(bloqueado=True, motivo="STOP", ate=inicio_dia + 86400)
        return livre

    # O último LOSS foi o 3º, 6º, 9º... do dia? Então é a pausa da roda:
    # 3º = 5 min, 6º = 10 min, 9º = 20 min, 12º = 5 min de novo...
    grande = tem_grande and n % ANTI_LOSS_A_CADA == 0
    if grande:
        vez = n // ANTI_LOSS_A_CADA - 1
        minutos = ANTI_LOSS_PAUSAS[vez % len(ANTI_LOSS_PAUSAS)]
    else:
        minutos = ANTI_LOSS_PAUSA_MIN
    livre["minutos"] = minutos
    livre["ultimo_loss"] = int(linhas[0]["entrada_em"])

    if minutos > 0:
        # A sequência (entrada + G1 + G2) termina 3 velas depois da entrada.
        fim = int(linhas[0]["fim"])
        ate = fim + minutos * 60
        if time.time() < ate:
            livre.update(bloqueado=True, motivo="PAUSA3" if grande else "PAUSA", ate=ate)

    return livre


def anti_loss_avisar_pausa():
    """Chamado logo depois que um LOSS final vai ao grupo.

    Se esse LOSS foi o 3º (6º, 9º...) do dia, avisa o grupo da pausa e da
    hora da volta. Vai pela mesma fila do Telegram, então chega DEPOIS do
    cartão de LOSS. Cada pausa é avisada uma vez só.
    """

    global _anti_loss_pausa_avisada

    estado = anti_loss_estado()

    if estado.get("motivo") != "PAUSA3":
        return

    chave = estado.get("ultimo_loss") or 0

    if not chave or chave == _anti_loss_pausa_avisada:
        return

    _anti_loss_pausa_avisada = chave

    # A hora da volta respeita também a espera entre sinais: na pausa de
    # 5 min, a espera de 10 min acaba um pouco depois.
    volta = max(
        estado["ate"],
        _ultima_entrada_enviada + TELEGRAM_ESPERA_ENTRE_ENTRADAS,
    )
    hora = datetime.fromtimestamp(volta, tz=FUSO_BR).strftime("%H:%M")

    # 18/12/2026: sem o número de LOSS no aviso (pedido do dono:
    # "cliente vai reclamar"). Só a pausa e a hora da volta.
    texto = (
        f"⏸ <b>PAUSA DE {estado['minutos']} MINUTOS</b>\n"
        "────────────\n"
        "Pausa para proteger a banca.\n"
        f"⏰ Os sinais voltam às {hora}.\n"
        "Respire e volte com a cabeça fria. 💙"
    )

    try:
        _executor_telegram.submit(_enviar_telegram_texto_sync, texto)
    except Exception:
        pass


def _anti_loss_avisar_stop(estado):
    """Avisa o grupo UMA vez por dia que o robô parou."""

    global _anti_loss_avisado_dia

    if estado.get("motivo") != "STOP":
        return

    hoje = datetime.now(FUSO_BR).strftime("%Y-%m-%d")

    if _anti_loss_avisado_dia == hoje:
        return

    _anti_loss_avisado_dia = hoje

    # 18/12/2026: sem o número de LOSS (mesmo motivo do aviso da pausa).
    texto = (
        "✅ <b>SINAIS DE HOJE ENCERRADOS</b>\n"
        "────────────\n"
        "Proteção da banca: voltamos à meia-noite (00:00).\n"
        "Descanse e volte com a cabeça fria. 💙"
    )

    try:
        threading.Thread(
            target=_enviar_telegram_texto_sync,
            args=(texto,),
            daemon=True,
        ).start()
    except Exception:
        pass


def pode_enviar_sinal_agora(par=None, entrada_em=None, sinal=None,
                            duracao_vela=None, origem="robo"):
    """True só se não houver sequência aberta e a espera
    mínima já tiver passado.

    duracao_vela: segundos de cada vela da operação (60 no robô; o
    MT4 pode mandar M5 = 300). A trava segura entrada + G1 + G2.
    origem: "robo" ou "mt4". O acompanhante só confere as do robô;
    as do MT4 são fechadas quando o EA manda o resultado.
    """

    global _ultima_entrada_enviada
    global _sequencia_aberta

    # Anti-loss primeiro, fora do cadeado (usa o banco).
    estado_al = anti_loss_estado()

    if estado_al["bloqueado"]:
        _anti_loss_avisar_stop(estado_al)
        return False

    agora = time.time()

    with _lock_espera_entrada:

        # 1) Tem operação em andamento?
        if _sequencia_aberta:

            idade = agora - _sequencia_aberta["criado_em"]

            # A TRAVA AGORA SEGUE A VELA, NÃO O RELÓGIO DO ENVIO
            #
            # Antes soltava 240-300 s depois do envio do sinal. Só
            # que o G2 fecha uns 240 s depois do envio — e o
            # resultado ainda precisava ser conferido. A trava
            # soltava ANTES do resultado sair, um sinal novo entrava
            # no grupo, e o resultado do anterior chegava depois,
            # no meio da operação nova. Era a "confusão" no grupo.
            #
            # Agora só solta 90 s depois que a vela do G2 FECHOU.
            entrada_aberta = int(_sequencia_aberta.get("entrada_em") or 0)
            vela_aberta = int(_sequencia_aberta.get("duracao") or TIMEFRAME)
            if entrada_aberta:
                livre = agora > entrada_aberta + 3 * vela_aberta + SEQUENCIA_FOLGA
            else:
                livre = idade >= SEQUENCIA_TEMPO_MAXIMO

            if not livre:
                return False

            # Passou do tempo máximo: provavelmente o resultado
            # nunca vai chegar. Libera para o grupo não morrer.
            print(
                "TELEGRAM: sequência de",
                _sequencia_aberta.get("par"),
                "sem resultado há",
                int(idade),
                "s — liberando.",
            )
            _sequencia_aberta = None

        # 2) Respiro depois do último resultado.
        if (
            _ultimo_resultado_em
            and agora - _ultimo_resultado_em < TELEGRAM_RESPIRO_RESULTADO
        ):
            return False

        # 3) Espera mínima entre entradas.
        if (
            _ultima_entrada_enviada
            and agora - _ultima_entrada_enviada
            < TELEGRAM_ESPERA_ENTRE_ENTRADAS
        ):
            return False

        # Marca ANTES de enviar. Se marcasse depois, dois
        # pares analisados no mesmo lote passariam juntos.
        _ultima_entrada_enviada = agora

        if par and entrada_em:
            _sequencia_aberta = {
                "par": str(par),
                "entrada_em": int(entrada_em),
                "sinal": str(sinal or "").upper(),
                "criado_em": agora,
                "conferidas": 0,
                "duracao": int(duracao_vela or TIMEFRAME),
                "origem": str(origem or "robo"),
            }

        return True


def encerrar_sequencia(par, entrada_em):
    """Libera o robô para o próximo sinal.

    Chamado quando o resultado (WIN, WIN 1G, WIN 2G ou LOSS)
    já foi anunciado no grupo.
    """

    global _sequencia_aberta
    global _ultimo_resultado_em

    with _lock_espera_entrada:

        aberta = _sequencia_aberta

        if not aberta:
            return

        if (
            aberta.get("par") == str(par)
            and int(aberta.get("entrada_em", 0)) == int(entrada_em)
        ):
            _sequencia_aberta = None
            _ultimo_resultado_em = time.time()


# ------------------------------------------------------------
# ANTECEDÊNCIA DA ENTRADA
# ------------------------------------------------------------
# A mensagem chegava às 16:54 mandando entrar às 16:54. Quando
# o aluno lia, a vela já estava correndo — não dava tempo de
# abrir a corretora e clicar.
#
# Empurrando 1 vela para frente, a mensagem chega com cerca de
# 1 minuto de aviso.
#
# TROCA CONSCIENTE: a análise lê a vela que acabou de fechar.
# Quanto mais longe a entrada, mais velha fica essa leitura.
# Sem tempo de aviso, porém, o sinal não serve para nada.
#
# Para 2 minutos de aviso, ponha VELAS_ANTECEDENCIA=2 no
# Render.
#
# Isto vale SÓ para o Telegram. O painel do site continua
# exatamente como está.

VELAS_ANTECEDENCIA = int(
    os.getenv("VELAS_ANTECEDENCIA", "1")
)


def adiantar_entrada(analise, velas=None):
    """Devolve uma CÓPIA com a entrada algumas velas à frente.

    O resultado WIN/LOSS é conferido na vela REAL da entrada,
    porque é esta cópia que vai para o banco — e é do banco
    que o worker tira o horário para conferir. A conferência
    segue honesta.
    """

    if velas is None:
        velas = VELAS_ANTECEDENCIA

    if velas <= 0:
        return analise

    entrada_em = analise.get("entrada_em")

    if not entrada_em:
        return analise

    novo = dict(analise)
    novo_ts = int(entrada_em) + (velas * TIMEFRAME)

    novo["entrada_em"] = novo_ts
    novo["entrada"] = datetime.fromtimestamp(
        novo_ts,
        tz=FUSO_BR,
    ).strftime("%H:%M")

    return novo


def escolher_imagem_sinal(sinal):
    return IMAGENS_TELEGRAM["call" if sinal == "CALL" else "put"]


def nivel_gale_atual(par, entrada_em):
    """Conta derrotas em velas IMEDIATAMENTE anteriores.

    A versão antiga só olhava "as 2 últimas derrotas do par",
    sem conferir QUANDO elas foram. Um LOSS de horas atrás
    fazia uma entrada nova, sem relação nenhuma, aparecer no
    grupo como "WIN 2G" — o aluno via um gale que nunca houve.

    Gale de verdade é vela colada na anterior. Se existir
    buraco de tempo, a sequência quebrou: é entrada nova.
    """

    if not _DB_PRONTO:
        return 0

    try:

        with _db_lock:

            conexao = _conectar_db()

            linhas = conexao.execute(
                """
                SELECT entrada_em, resultado FROM historico_sinais
                 WHERE par = ?
                   AND resultado IN ('WIN', 'LOSS')
                   AND entrada_em < ?
                   AND entrada_em >= ?
              ORDER BY entrada_em DESC
                 LIMIT 2
                """,
                (
                    str(par),
                    int(entrada_em),
                    int(entrada_em) - (2 * TIMEFRAME),
                ),
            ).fetchall()

            conexao.close()

    except Exception:

        return 0

    nivel = 0
    esperado = int(entrada_em) - TIMEFRAME

    for linha in linhas:

        # Buraco no tempo: não é sequência de gale.
        if int(linha["entrada_em"]) != esperado:
            break

        if linha["resultado"] != "LOSS":
            break

        nivel += 1
        esperado -= TIMEFRAME

    return nivel


def montar_resultado_telegram(par, sinal, entrada_em, resultado):
    """Devolve (caminho_da_imagem, legenda) pro resultado,
    já considerando em que Gale ele aconteceu.
    """

    nivel = nivel_gale_atual(par, entrada_em)

    hora_entrada = datetime.fromtimestamp(
        entrada_em,
        tz=FUSO_BR,
    ).strftime("%H:%M")

    if resultado == "WIN":

        if nivel == 0:
            imagem = IMAGENS_TELEGRAM["win"]
            titulo = "WIN"
            rodape = ""
        elif nivel == 1:
            imagem = IMAGENS_TELEGRAM["win_g1"]
            titulo = "WIN 1G"
            rodape = "\n🔥 Recuperado no gale 1."
        else:
            imagem = IMAGENS_TELEGRAM["win_g2"]
            titulo = "WIN 2G"
            rodape = "\n🔥 Recuperado no gale 2."

        recuperado = (
            f"🔁 Recuperado em G{nivel}\n" if nivel > 0 else ""
        )

        caption = (
            f"✅ <b>{titulo}</b> · {nome_bonito(par)}\n"
            "────────────\n"
            f"🔁 Entrada das {hora_entrada}\n"
            f"🎯 Direção {sinal} · M1\n"
            f"{recuperado}"
            f"{rodape}"
        )

        return imagem, caption

    # LOSS
    imagem = IMAGENS_TELEGRAM["loss"]

    # A mensagem antiga prometia "Segue pro Gale 1", mas o robô
    # NÃO emite sinal de gale. O aluno ficava esperando uma
    # entrada que nunca chegava. O texto agora diz só o que é
    # verdade: o gale existe, é opcional e é decisão dele.
    if nivel < 2:
        rodape = "\n🔁 Martingale: até G2 (opcional)"
    else:
        rodape = "\n⛔ Sequência encerrada no Gale 2."

    caption = (
        f"❌ <b>LOSS</b> · {nome_bonito(par)}\n"
        "────────────\n"
        f"🔁 Entrada das {hora_entrada}\n"
        f"🎯 Direção {sinal} · M1"
        f"{rodape}"
    )

    return imagem, caption

def montar_resultado_gale(par, sinal, entrada_em, resultado, etapa):
    """Mensagem do resultado já com a etapa do gale.

    Diferente da versão antiga, a etapa NÃO é adivinhada
    olhando o histórico: ela vem da própria conferência das
    três velas da mesma entrada. Sem adivinhação, sem gale
    falso.
    """

    hora_entrada = datetime.fromtimestamp(
        int(entrada_em),
        tz=FUSO_BR,
    ).strftime("%H:%M")

    try:
        etapa = int(etapa)
    except (TypeError, ValueError):
        etapa = 0

    if resultado == "WIN":

        if etapa == 0:
            imagem = IMAGENS_TELEGRAM["win"]
            titulo = "WIN"
            linha_etapa = ""
            rodape = "\n🔥 Entrada vencedora."
        elif etapa == 1:
            imagem = IMAGENS_TELEGRAM["win_g1"]
            titulo = "WIN 1G"
            linha_etapa = "🔁 Recuperado em G1\n"
            rodape = "\n🔥 Recuperado no gale 1."
        else:
            imagem = IMAGENS_TELEGRAM["win_g2"]
            titulo = "WIN 2G"
            linha_etapa = "🔁 Recuperado em G2\n"
            rodape = "\n🔥 Recuperado no gale 2."

        caption = (
            f"✅ <b>{titulo}</b> · {nome_bonito(par)}\n"
            "────────────\n"
            f"↩️ Entrada das {hora_entrada}\n"
            f"📌 Direção {sinal} · M1\n"
            f"{linha_etapa}"
            f"{rodape}"
        )

        return imagem, caption

    if resultado == "EMPATE":

        # Vela sem movimento. Na maioria das corretoras o valor
        # volta, então não é derrota. Não existe imagem própria
        # para isto; se o arquivo não estiver no servidor, só o
        # texto é enviado — o que já basta.
        caption = (
            f"⚪ <b>EMPATE</b> · {nome_bonito(par)}\n"
            "────────────\n"
            f"↩️ Entrada das {hora_entrada}\n"
            f"📌 Direção {sinal} · M1\n"
            "\n➖ Vela fechou no mesmo preço."
        )

        return IMAGENS_TELEGRAM.get("empate"), caption

    # LOSS — só chega aqui depois de perder entrada, G1 e G2.
    caption = (
        f"❌ <b>LOSS</b> · {nome_bonito(par)}\n"
        "────────────\n"
        f"↩️ Entrada das {hora_entrada}\n"
        f"📌 Direção {sinal} · M1\n"
        "🔁 Etapas  entrada + G1 + G2\n"
        "\n⛔ Sequência encerrada."
    )

    return IMAGENS_TELEGRAM["loss"], caption


# ============================================================
# CONFIGURAÇÃO
# ============================================================

TIMEFRAME = 60
CANDLE_COUNT = 100

# OTC (funciona 24h, inclusive fim de semana).
# Espelha a lista do Forex normal, com o sufixo -OTC.
# Se algum par não existir na corretora, ele simplesmente
# falha na busca e aparece como erro no card — os outros
# continuam funcionando normalmente.
# OTC — OS OITO QUE A CORRETORA TEM
#
# A IQ Option só oferece estes oito como OTC. Todos os outros
# nomes testados em /testar-ativos TRAVARAM: AUDJPY-OTC,
# EURCAD-OTC, GBPAUD-OTC, CADJPY-OTC, EURAUD-OTC, AUDUSD-OTC e
# USDCAD-OTC.
#
# HISTÓRICO DESTA LISTA
#
# 19/09 — ficaram só cinco. Em 519 operações, três estavam
#         abaixo do ponto de empate (53,8%):
#
#             GBPJPY-OTC   57 ops   49,1%
#             EURGBP-OTC   71 ops   46,5%
#             USDJPY-OTC   75 ops   45,3%
#
# 26/09 — os três VOLTARAM, para uma nova medição. Motivos:
#         a medição antiga foi feita com o conferidor travado
#         (enxergava só parte dos sinais) e com outro filtro de
#         força. Agora os dados chegam completos.
#
# PRAZO: uma semana. Depois disso, olhe /historico e tire de
# novo quem continuar abaixo de 53,8% com 30+ operações.
PARES = [
    "EURUSD-OTC",
    "GBPUSD-OTC",
    "EURJPY-OTC",
    "NZDUSD-OTC",
    # USDCHF-OTC SAIU em 17/12/2026: não aparece para o aluno na
    # IQ Option (o produtor conferiu), então o aluno não conseguia
    # entrar no sinal.
    "GBPJPY-OTC",   # em nova medição desde 26/09
    "EURGBP-OTC",   # em nova medição desde 26/09
    "USDJPY-OTC",   # em nova medição desde 26/09
]

# Forex "normal" (mercado aberto, sem ser OTC).
# Só retorna dado quando o mercado real está aberto
# (dias úteis, fora do horário OTC-only).
PARES_FOREX = [
    "EURUSD",
    "GBPUSD",
    "USDJPY",
    "EURJPY",
    "AUDUSD",
    "USDCAD",
    "USDCHF",
    "AUDJPY",
    "NZDUSD",
    "EURCAD",
    "GBPAUD",
    "CADJPY",
    "EURAUD",

    # Aprovados em /testar-ativos em 27/10:
    "EURCHF",
    "AUDCAD",

    # SAÍRAM EM 26/09: GBPJPY e EURGBP.
    #
    # Perderam NOS DOIS MERCADOS, em medições separadas:
    #
    #              Forex         OTC
    #   GBPJPY    45,5%    49,1% (57 ops)
    #   EURGBP    36,4%    46,5% (71 ops)
    #
    # O ponto de empate é 53,8%. A mesma moeda perdendo no
    # mercado real e no OTC não é sorte — é o par que não combina
    # com esta estratégia.
    #
    # Os outros 13 ainda têm pouco dado (cerca de 5 operações
    # cada) e ficam até o /historico mostrar mais. De olho no
    # USDJPY: no OTC fazia 45,3% em 75 operações.
]

# CRIPTO (funciona 24h, inclusive fim de semana).
#
# Substituiu a lista de AÇÕES em 17/09. Motivo: ação só tem
# pregão das 10:30 às 17:00 em dia útil, então o painel ficava
# apagado a maior parte do tempo. Cripto roda direto, igual ao
# OTC.
#
# A variável continua se chamando PARES_ACOES e o mercado
# continua sendo "acoes" na URL. É de propósito: trocar o nome
# obrigaria a mexer também no sinais.php e no sinais.js, e um
# deles quebrado apaga o painel inteiro sem avisar. O nome é
# etiqueta; o que vale é o conteúdo.
#
# SÓ NOMES CONFIRMADOS em /testar-ativos:
#   BTCUSD, ETHUSD, XRPUSD -> 20 velas, dado fresco
#
# TRAVARAM no teste, NÃO adicionar:
#   LTCUSD, ADAUSD, SOLUSD
#
# POR QUE SÓ TRÊS
#
# Na tela da corretora aparecem dezenas de criptos, mas quase
# todas são "PerpFuture" — futuro perpétuo, que é outro
# produto. Não existe vela de 1 minuto para ganhar ou perder
# nelas, então não servem para sinal M1.
#
# COMO ADICIONAR MAIS COM SEGURANÇA
#
#   1. /testar-ativos?nomes=NOME1,NOME2
#   2. Só os que disserem PODE ADICIONAR entram aqui.
#   3. Dois por vez, nunca dez.
#
# Um nome errado não dá erro: ele TRAVA a biblioteca, gasta o
# tempo da rodada e derruba o painel inteiro — inclusive o de
# Forex, que estava saudável.
PARES_ACOES = [
    "BTCUSD",
    "ETHUSD",
    "XRPUSD",

    # Aprovados em /testar-ativos em 26/09, um de cada vez:
    "TRXUSD",   # Tron
    "BCHUSD",   # Bitcoin Cash
    "ETCUSD",   # Ethereum Classic
    "XLMUSD",   # Stellar
    "LTCUSD",   # Litecoin — tinha travado quando testado junto
                #   com outros dois; sozinho, passou.
    "ZECUSD",   # ZCash

    # FORA DA LISTA DE PROPÓSITO:
    #
    #   USDT  — moeda presa ao dólar, o preço não se mexe.
    #           Vela de 1 minuto daria empate quase sempre.
    #   TRUMP — travou a conexão no teste.
    #   SOLUSD, ADAUSD — ainda sem teste isolado.
    #
    # COM NOVE MOEDAS: o painel mostra 5 por vez e troca a cada
    # 3 minutos, então cada moeda volta à tela a cada ~5 minutos.
]



def _par_conhecido(par):
    """Só aceita nomes que já estão nas listas acima.

    Um nome errado não dá erro: ele TRAVA a biblioteca da corretora
    e derruba o painel inteiro. As rotas públicas (/candles,
    /candles/<par>, /resultado/<par>, /velas-antigas/<par>) recusam
    qualquer nome que não esteja aqui. Para testar um nome novo,
    use /testar-ativos (com senha).
    """
    par = str(par or "").strip().upper()
    return par in PARES or par in PARES_FOREX or par in PARES_ACOES


ESTRATEGIA = (
    "MHI + RSI + EMA21/50 + "
    "Rompimento + Pullback + Tendência"
)

# ============================================================
# APERTO DO FILTRO — QUANTOS SINAIS APARECEM
# ============================================================
#
# COMO A PONTUAÇÃO FUNCIONA
#
# Cada indicador dá pontos para um lado. O máximo é 8:
#
#     Tendência (EMA 21/50) .... 2
#     Rompimento ............... 2
#     Pullback ................. 2
#     Fibonacci (zona de ouro) . 2
#     RSI ...................... 1
#     MHI ...................... 1
#
# Para virar CALL ou PUT, o lado vencedor precisa de DUAS
# coisas ao mesmo tempo:
#
#     PONTUACAO_MINIMA -> quantos pontos ele somou
#     DIFERENCA_MINIMA -> por quanto ele ganhou do outro lado
#
# O segundo é o que importa de verdade. Ele mede CONCORDÂNCIA:
# um 5x0 é bem melhor que um 5x4, mesmo os dois tendo 5 pontos.
#
# HISTÓRICO DESTE AJUSTE
#
#   4 e 3 -> sinal demais, muitos fracos. Gerava reclamação.
#   6 e 6 -> quase nenhum sinal aparecia.
#   5 e 5 -> meio-termo, mas o painel ficava muito tempo em
#            AGUARDANDO e o aluno achava que tinha travado.
#   5 e 4 -> o de agora. Mantém a exigência de pontos e
#            afrouxa um pouco a margem: passa o 5x1, que antes
#            era barrado, e continua barrando o 5x2 e o 4x0.
#
# COMO AJUSTAR SEM MEXER NO CÓDIGO
#
# No Render, em Environment:
#
#   PONTUACAO_MINIMA=6  e  DIFERENCA_MINIMA=5  -> mais rígido
#   PONTUACAO_MINIMA=4  e  DIFERENCA_MINIMA=3  -> mais frouxo
#
# CONSELHO: antes de afrouxar mais, olhe /historico. Ele mostra
# a taxa de acerto real por faixa de força. Se os sinais fracos
# estiverem perdendo, afrouxar só aumenta a perda — e o aluno
# que leva três seguidas sai do grupo.
PONTUACAO_MINIMA_PADRAO = max(1, min(8, int(
    os.getenv("PONTUACAO_MINIMA", "6")
)))

# 15/11/2026: subiu de 4 para 5, e depois para 6 (pedido do Daniel).
# Nos 902 sinais conferidos, os de força MÉDIA (diferença 3-4)
# acertaram só 46,5%, contra 52,8% dos FORTE (5-6) e 54,6% dos
# MUITO FORTE (7+). Com 6, saem só os FORTE de diferença 6 e os
# MUITO FORTE. Conferir de novo em 29/11 com /historico.
DIFERENCA_MINIMA_PADRAO = max(1, min(8, int(
    os.getenv("DIFERENCA_MINIMA", "5")
)))

# FILTRO DO SITE SEPARADO DO TELEGRAM (18/12/2026)
# O dono pediu: site e Telegram separados. O Telegram (worker)
# continua com PONTUACAO_MINIMA / DIFERENCA_MINIMA (6/5).
# Os painéis do site (aluno abrindo a página) usam este filtro,
# mais solto (5/4). Motivo: o site olha só 5 pares a cada 3 min e,
# com 6/5, ficava quase sempre em AGUARDE (os pares davam 5x1).
# O resto vale igual para os dois: histórico e bloqueio 7+.
# O placar, a pausa anti-loss e as imagens do grupo contam só os
# sinais do grupo (avisado_tg = 1); este filtro não mexe neles.
# Para mudar sem mexer no código: PONTUACAO_MINIMA_SITE e
# DIFERENCA_MINIMA_SITE no Render.
PONTUACAO_MINIMA_SITE = max(1, min(8, int(
    os.getenv("PONTUACAO_MINIMA_SITE", "5")
)))
DIFERENCA_MINIMA_SITE = max(1, min(8, int(
    os.getenv("DIFERENCA_MINIMA_SITE", "4")
)))

# Não manda sinal com diferença de 7+ pontos ("MUITO FORTE"): no
# histórico real esses acertaram menos (44%) que os FORTE (51%).
# BLOQUEAR_MUITO_FORTE=0 no Render volta como era antes.
BLOQUEAR_MUITO_FORTE = os.getenv("BLOQUEAR_MUITO_FORTE", "1").strip() != "0"

# ============================================================
# CONEXÃO PERSISTENTE
# ============================================================

_iq = None
_lock = threading.Lock()
_ultima_conexao = 0

# ------------------------------------------------------------
# CADEADO QUE PODE SER ABANDONADO
# ------------------------------------------------------------
# A biblioteca da corretora às vezes TRAVA por dentro e a thread
# nunca termina. Com um cadeado comum, ela leva o cadeado junto:
# não solta nunca, e nenhuma conexão nova é possível até o
# servidor reiniciar. No log isso aparecia assim, repetindo sem
# parar:
#
#   CONEXAO: cadeado preso por uma thread travada
#   "GET /candles?mercado=forex" 503
#
# O "finally" não resolve esse caso — ele só roda quando a função
# termina, e ela não termina.
#
# Guardando QUANDO o cadeado foi pego, dá para reconhecer a
# situação: se passou muito mais tempo que qualquer conexão
# honesta levaria, a thread está morta para todos os efeitos.
# Aí abandonamos o cadeado e criamos outro.
#
# A thread velha continua pendurada em algum lugar da memória,
# mas não atrapalha mais ninguém. O pool também é reciclado, que
# é o mesmo tratamento que já existia para threads abandonadas.
_lock_pego_em = 0
_lock_troca = threading.Lock()

# Depois disso, o cadeado é dado como perdido.
# Conexão honesta cabe em CONEXAO_TIMEOUT; o dobro mais folga é
# tempo de sobra para não abandonar um cadeado ainda em uso.
CADEADO_PERDIDO_SEG = 60

# ------------------------------------------------------------
# FREIO DEPOIS DE FALHAS SEGUIDAS
# ------------------------------------------------------------
# Quando a corretora para de aceitar conexão, CADA tentativa
# deixa uma thread pendurada — a biblioteca trava por dentro e
# nunca devolve. O worker tenta de 3 em 3 minutos e cada visita
# ao painel tenta de novo. Em pouco tempo são dezenas de threads
# mortas e uma enxurrada de tentativas na corretora.
#
# Isso pode piorar a situação: corretora costuma bloquear
# temporariamente quem insiste demais. Ou seja, o remédio vira
# parte da doença.
#
# Depois de algumas falhas seguidas, paramos de tentar por uns
# minutos. O serviço responde com um erro claro em vez de travar,
# e a corretora tem tempo de liberar.
#
# Um único sucesso zera a contagem.
FALHAS_ATE_FREIO = int(os.getenv("FALHAS_ATE_FREIO", "3"))
FREIO_SEGUNDOS = int(os.getenv("FREIO_SEGUNDOS", "60"))

_falhas_seguidas = 0
_freio_ate = 0


def _limpeza_total(motivo=""):
    """Joga fora TUDO que pode estar entupido e recomeça limpo.

    POR QUE ISTO EXISTE
    -------------------
    O robô já sabia contar falhas e descansar, mas nunca
    LIMPAVA o que estava entupido. Então ele descansava,
    voltava, esbarrava nas mesmas threads travadas e falhava
    de novo — a noite inteira, sem sair do lugar.

    Aqui, depois de algumas falhas seguidas, ele faz sozinho o
    mesmo que um Manual Deploy fazia à mão:

      1. troca o cadeado da conexão por um novo
      2. joga fora o pool de threads e cria outro
      3. zera a contagem de threads travadas
      4. descarta a sessão da corretora

    As threads velhas continuam penduradas em algum canto da
    memória, mas não seguram mais nada.
    """

    global _lock, _lock_pego_em
    global _executor_candles, _threads_travadas
    global _iq

    # 1) Cadeado novo. A thread velha ainda segura o antigo,
    #    mas ninguém mais espera por ele.
    try:
        with _lock_troca:
            _lock = threading.Lock()
            _lock_pego_em = 0
    except Exception:
        pass

    # 2) Pool novo. shutdown sem esperar: as travadas seguem
    #    penduradas, o pool novo já nasce com todas as vagas.
    try:
        antigo = _executor_candles
        _executor_candles = concurrent.futures.ThreadPoolExecutor(
            max_workers=MAX_WORKERS_POOL
        )
        antigo.shutdown(wait=False)
    except Exception:
        pass

    # 3) Contagem zerada, senão o próximo socorro viria cedo
    #    demais.
    try:
        with _pool_lock:
            _threads_travadas = 0
    except Exception:
        pass

    # 4) Sessão descartada: a próxima conexão começa do zero.
    _iq = None

    print("CONEXAO: limpeza total —", motivo)


def _registrar_falha_conexao(motivo=None):
    """Conta a falha e liga o freio quando passa do limite.

    O MOTIVO é guardado para a página /diagnostico poder mostrar
    o que a corretora respondeu. Antes ele era jogado fora, e a
    única forma de saber era caçar no Logs do Render.
    """

    global _falhas_seguidas, _freio_ate
    global _ultimo_erro_conexao, _ultimo_erro_em

    if motivo:
        _ultimo_erro_conexao = str(motivo)[:300]
        _ultimo_erro_em = int(time.time())

    _falhas_seguidas += 1

    if _falhas_seguidas >= FALHAS_ATE_FREIO and _freio_ate <= time.time():
        _freio_ate = time.time() + FREIO_SEGUNDOS
        print(
            "CONEXAO:", _falhas_seguidas,
            "falhas seguidas — parando de tentar por",
            FREIO_SEGUNDOS // 60, "min."
        )

        # ANTES de descansar, limpa a casa.
        #
        # Sem isto o descanso não adiantava: o robô voltava,
        # esbarrava nas MESMAS threads travadas e falhava de
        # novo. Era o ciclo que deixava o grupo mudo por horas
        # até alguém dar Manual Deploy na mão.
        try:
            _limpeza_total(
                str(_falhas_seguidas) + " falhas seguidas"
            )
        except Exception:
            pass


def _registrar_sucesso_conexao():
    """Um sucesso apaga o histórico de falhas."""

    global _falhas_seguidas, _freio_ate

    if _falhas_seguidas:
        print("CONEXAO: voltou a funcionar.")

    _falhas_seguidas = 0
    _freio_ate = 0


def _no_freio():
    """True enquanto estamos descansando das falhas."""
    return time.time() < _freio_ate


def _cadeado_travado():
    """True quando o cadeado está preso há tempo demais."""
    if _lock_pego_em <= 0:
        return False
    return (time.time() - _lock_pego_em) > CADEADO_PERDIDO_SEG


def _abandonar_cadeado():
    """Joga fora o cadeado preso e põe um novo no lugar.

    A troca acontece dentro de _lock_troca para dois pedidos
    simultâneos não criarem dois cadeados diferentes — o que
    deixaria duas conexões rodando ao mesmo tempo.
    """

    global _lock, _lock_pego_em, _executor_candles

    with _lock_troca:

        # Outro pedido pode ter trocado enquanto esperávamos aqui.
        if not _cadeado_travado():
            return False

        _lock = threading.Lock()
        _lock_pego_em = 0

    # A thread travada segue segurando o cadeado velho, e ocupa
    # uma vaga do pool para sempre. Reciclar o pool devolve as
    # vagas — mesmo tratamento que registrar_thread_travada já dá.
    try:
        antigo = _executor_candles
        _executor_candles = concurrent.futures.ThreadPoolExecutor(
            max_workers=MAX_WORKERS_POOL
        )
        antigo.shutdown(wait=False)
    except Exception:
        pass

    print(
        "CONEXAO: cadeado abandonado apos",
        CADEADO_PERDIDO_SEG,
        "s travado. Conexao liberada."
    )
    return True


# ============================================================
# BANCO DE HISTÓRICO (SQLite)
# ============================================================
#
# Guarda o CONTEXTO de cada sinal no momento em que ele nasce,
# e depois grava o resultado quando o candle de entrada fecha.
#
# Por que SQLite e não JSON:
#   - grava sem reescrever o arquivo inteiro
#   - a chave única impede resultado duplicado
#   - aguenta duas requisições ao mesmo tempo
#
# ATENÇÃO SOBRE PERSISTÊNCIA NO RENDER:
#   No plano gratuito o disco é efêmero. O histórico sobrevive
#   a reinícios do worker, mas é APAGADO a cada novo deploy.
#   Para histórico permanente é preciso anexar um disco no
#   Render e apontar HISTORICO_DB para dentro dele.
#   Ex.: HISTORICO_DB=/var/data/historico.db
# ============================================================

CAMINHO_DB = os.getenv(
    "HISTORICO_DB",
    "historico_sinais.db"
)

_db_lock = threading.Lock()

# Amostra mínima antes de o histórico poder influenciar.
# Abaixo disso, a estratégia técnica decide sozinha.
MINIMO_AMOSTRA = 15

# Abaixo desta taxa, com amostra suficiente, o sinal é
# bloqueado. 53,8% é o ponto de equilíbrio com pagamento
# de 86%; 45% é uma margem tolerante abaixo disso.
TAXA_BLOQUEIO = 45.0

# Acima desta taxa a combinação recebe reforço.
TAXA_REFORCO = 58.0

# Teto do ajuste. O histórico ajuda ou atrapalha, nunca manda.
AJUSTE_MAXIMO = 2

# Quantos registros recentes entram na conta.
JANELA_HISTORICO = 200

# Registros mais novos que isto pesam o dobro.
RECENTES_PESO_DOBRO = 50


def _conectar_db():
    """Abre a conexão do SQLite já configurada.

    check_same_thread=False porque o Flask atende em threads
    diferentes. O acesso é serializado por _db_lock.
    """

    conexao = sqlite3.connect(
        CAMINHO_DB,
        timeout=10,
        check_same_thread=False,
    )

    conexao.row_factory = sqlite3.Row

    return conexao


def iniciar_db():
    """Cria a tabela se ela ainda não existir.

    Nunca levanta exceção: se o disco for somente leitura, o
    sistema segue funcionando sem aprendizado.
    """

    try:

        with _db_lock:

            conexao = _conectar_db()

            conexao.execute("""
                CREATE TABLE IF NOT EXISTS historico_sinais (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    par          TEXT    NOT NULL,
                    entrada_em   INTEGER NOT NULL,
                    sinal        TEXT    NOT NULL,
                    pontos_call  INTEGER,
                    pontos_put   INTEGER,
                    diferenca    INTEGER,
                    forca        TEXT,
                    tendencia    TEXT,
                    rsi          REAL,
                    mhi          TEXT,
                    rompimento   TEXT,
                    pullback     TEXT,
                    fibo         TEXT,
                    pivo         TEXT,
                    hora         TEXT,
                    resultado    TEXT,
                    criado_em    INTEGER,
                    resolvido_em INTEGER,
                    UNIQUE (par, entrada_em, sinal)
                )
            """)

            conexao.execute("""
                CREATE INDEX IF NOT EXISTS idx_combinacao
                ON historico_sinais (par, sinal, forca, resultado)
            """)

            # ------------------------------------------------------
            # COLUNAS DO RESULTADO QUE O GRUPO VIU
            # ------------------------------------------------------
            # O SQLite não tem "ADD COLUMN IF NOT EXISTS": rodar de novo
            # numa tabela que já tem a coluna dá erro. Por isso cada uma
            # vai no seu próprio try — a segunda vez simplesmente falha
            # em silêncio, que é o comportamento desejado.
            for coluna, tipo in (
                ("resultado_final", "TEXT"),
                ("etapa_final", "INTEGER"),
                ("avisado_tg", "INTEGER"),
            ):
                try:
                    conexao.execute(
                        "ALTER TABLE historico_sinais "
                        f"ADD COLUMN {coluna} {tipo}"
                    )
                except Exception:
                    pass

            # ------------------------------------------------------
            # RELATÓRIOS JÁ ENVIADOS
            # ------------------------------------------------------
            # Uma linha por relatório mandado, com a chave
            # "AAAA-MM-DD|SESSÃO". O worker roda de 3 em 3 minutos e
            # tentaria mandar o mesmo relatório a cada volta; o INSERT
            # OR IGNORE só passa na primeira vez.
            #
            # Fica no banco, não na memória: assim um reinício do
            # servidor não faz o grupo receber o relatório duas vezes.
            conexao.execute("""
                CREATE TABLE IF NOT EXISTS relatorios_enviados (
                    chave      TEXT PRIMARY KEY,
                    enviado_em INTEGER
                )
            """)

            # ------------------------------------------------------
            # CONTROLE DA LIMPEZA DIÁRIA
            # ------------------------------------------------------
            # Mesma ideia da tabela acima: uma linha por dia já
            # limpo. O worker roda de 3 em 3 minutos e tentaria
            # limpar a cada volta; o INSERT OR IGNORE deixa passar
            # só a primeira do dia.
            conexao.execute("""
                CREATE TABLE IF NOT EXISTS manutencao_feita (
                    chave     TEXT PRIMARY KEY,
                    feita_em  INTEGER
                )
            """)

            # ------------------------------------------------------
            # SINAIS DO MT4 (rota /mt4/sinal, arquivo mt4.py)
            # ------------------------------------------------------
            # Separado do historico_sinais de proposito: o MT4 nao
            # entra no aprendizado nem na conferencia do worker.
            # Serve para: nao mandar repetido (mesmo depois de um
            # deploy), so mandar o resultado de entrada que foi ao
            # grupo, e contar o LOSS do MT4 no anti-loss.
            conexao.execute("""
                CREATE TABLE IF NOT EXISTS mt4_sinais (
                    par             TEXT    NOT NULL,
                    entrada_em      INTEGER NOT NULL,
                    indicador       TEXT    NOT NULL,
                    sinal           TEXT,
                    duracao         INTEGER,
                    no_grupo_robo   INTEGER DEFAULT 0,
                    avisado         INTEGER DEFAULT 0,
                    resultado_final TEXT,
                    etapa           INTEGER,
                    criado_em       INTEGER,
                    PRIMARY KEY (par, entrada_em, indicador)
                )
            """)

            # ------------------------------------------------------
            # LISTAS DO GRUPO GRÁTIS (18/12/2026)
            # ------------------------------------------------------
            # Uma linha por lista ("AAAA-MM-DD|09"), com os sinais e
            # resultados em JSON. Assim um reinício no meio da lista
            # não zera a conta de 5.
            conexao.execute("""
                CREATE TABLE IF NOT EXISTS gratis_listas (
                    chave         TEXT PRIMARY KEY,
                    dados         TEXT NOT NULL,
                    atualizado_em INTEGER
                )
            """)

            conexao.commit()
            conexao.close()

        return True

    except Exception:

        return False


_DB_PRONTO = iniciar_db()


def faixa_forca(pontos_call, pontos_put):
    """Agrupa a diferença de pontos em faixas.

    Sem isso cada placar (7x1, 8x2...) viraria uma combinação
    diferente e nunca juntaria amostra suficiente.
    """

    try:
        diferenca = abs(int(pontos_call) - int(pontos_put))
    except Exception:
        return "FRACA"

    if diferenca >= 7:
        return "MUITO_FORTE"

    if diferenca >= 5:
        return "FORTE"

    if diferenca >= 3:
        return "MEDIA"

    return "FRACA"


def registrar_sinal(par, analise):
    """Guarda o contexto de um sinal recém-gerado.

    Só grava CALL/PUT: AGUARDANDO não tem o que conferir.
    A chave única (par, entrada_em, sinal) impede duplicata
    quando o mesmo candle é buscado mais de uma vez.

    Retorna True SÓ quando a linha é realmente NOVA (inserida
    agora pela primeira vez). Uma tentativa repetida do mesmo
    candle/sinal (o painel gira e rebusca o mesmo par) devolve
    False, mesmo sem erro — isso é o que permite notificar o
    Telegram uma única vez por sinal, nunca a cada rotação.
    """

    if not _DB_PRONTO:
        return False

    try:

        sinal = analise.get("sinal")
        entrada_em = analise.get("entrada_em")

        if sinal not in ("CALL", "PUT") or not entrada_em:
            return False

        mhi = analise.get("mhi") or {}

        with _db_lock:

            conexao = _conectar_db()

            cursor = conexao.execute(
                """
                INSERT OR IGNORE INTO historico_sinais (
                    par, entrada_em, sinal,
                    pontos_call, pontos_put, diferenca, forca,
                    tendencia, rsi, mhi, rompimento, pullback,
                    fibo, pivo, hora, resultado, criado_em
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    NULL, ?
                )
                """,
                (
                    str(par),
                    int(entrada_em),
                    str(sinal),
                    int(analise.get("pontos_call") or 0),
                    int(analise.get("pontos_put") or 0),
                    abs(
                        int(analise.get("pontos_call") or 0)
                        - int(analise.get("pontos_put") or 0)
                    ),
                    faixa_forca(
                        analise.get("pontos_call"),
                        analise.get("pontos_put"),
                    ),
                    str(analise.get("tendencia") or ""),
                    (
                        float(analise.get("rsi"))
                        if analise.get("rsi") is not None
                        else None
                    ),
                    str(mhi.get("direcao") or ""),
                    str(analise.get("rompimento") or ""),
                    str(analise.get("pullback") or ""),
                    str(analise.get("fibo") or ""),
                    str(analise.get("pivo") or ""),
                    str(analise.get("hora") or ""),
                    int(time.time()),
                ),
            )

            conexao.commit()
            linha_nova = cursor.rowcount > 0
            conexao.close()

        return linha_nova

    except Exception:

        # Falha no histórico nunca pode derrubar a rota.
        return False


def registrar_resultado_historico(par, entrada_em, sinal, resultado):
    """Grava WIN/LOSS no sinal correspondente.

    Regras:
      - só atualiza linha cujo resultado ainda é NULL, então
        um resultado antigo NUNCA é modificado;
      - a linha é achada pela chave exata do sinal, então não
        há como um resultado cair no sinal errado;
      - consultar o mesmo resultado várias vezes não duplica.
    """

    if not _DB_PRONTO:
        return False

    # EMPATE também é gravado: tira o sinal da fila de pendentes.
    # As contas de taxa usam só WIN e LOSS, então não muda nada nelas.
    if resultado not in ("WIN", "LOSS", "EMPATE"):
        return False

    try:

        with _db_lock:

            conexao = _conectar_db()

            cursor = conexao.execute(
                """
                UPDATE historico_sinais
                   SET resultado = ?, resolvido_em = ?
                 WHERE par = ?
                   AND entrada_em = ?
                   AND sinal = ?
                   AND resultado IS NULL
                """,
                (
                    resultado,
                    int(time.time()),
                    str(par),
                    int(entrada_em),
                    str(sinal),
                ),
            )

            conexao.commit()
            alterou = cursor.rowcount > 0
            conexao.close()

        return alterou

    except Exception:

        return False


def registrar_final_historico(par, entrada_em, sinal, final, etapa):
    """Guarda o resultado que o GRUPO viu, com o gale considerado.

    POR QUE ISTO EXISTE
    -------------------
    A coluna 'resultado' guarda o m1: só a vela de entrada, sem gale.
    É ela que alimenta o aprendizado, e está certo assim — um "WIN 2G"
    nasceu de uma leitura errada, e contar como acerto ensinaria o
    sistema a repetir o erro.

    Mas o grupo não viu isso. O grupo viu "WIN 1G" e entendeu vitória.
    Um relatório montado só com o m1 mostraria ❌ num sinal que o aluno
    acompanhou como ganho — e ele reclamaria, com razão.

    Então guardamos os dois. Cada um serve a uma pergunta diferente:
      resultado       -> a estratégia acertou de primeira?
      resultado_final -> a operação, com gale, terminou ganhando?

    Função separada de propósito: assim o caminho que já funciona não
    muda em nada.
    """

    if not _DB_PRONTO:
        return False

    if final not in ("WIN", "LOSS", "EMPATE"):
        return False

    try:

        with _db_lock:

            conexao = _conectar_db()

            conexao.execute(
                """
                UPDATE historico_sinais
                   SET resultado_final = ?, etapa_final = ?
                 WHERE par = ?
                   AND entrada_em = ?
                   AND sinal = ?
                """,
                (
                    str(final),
                    int(etapa or 0),
                    str(par),
                    int(entrada_em),
                    str(sinal),
                ),
            )

            conexao.commit()
            conexao.close()

        return True

    except Exception:

        return False


# ------------------------------------------------------------
# QUEM JA FOI ANUNCIADO NO GRUPO
# ------------------------------------------------------------
# O banco continua guardando (serve depois de reiniciar), mas
# esta lista na memoria e a fonte principal.
#
# Por que: o resultado so vai ao grupo se a entrada foi
# anunciada. Quando a gravacao no banco falhava por qualquer
# motivo, a marca nao existia e o resultado NUNCA saia — o
# aluno via entrada atras de entrada, sem nenhum resultado, e
# a trava so soltava por tempo, 10 minutos depois.
#
# Com a lista na memoria isso nao acontece mais: mesmo sem
# banco, dentro da mesma execucao o robo sabe o que anunciou.

_AVISADOS_TG = set()
_AVISADOS_TG_LIMITE = 500


def _chave_aviso(par, entrada_em, sinal):
    try:
        return (str(par).upper(), int(entrada_em), str(sinal).upper())
    except Exception:
        return None


def marcar_avisado_telegram(par, entrada_em, sinal):
    """Marca que a ENTRADA deste sinal foi anunciada no grupo.

    So um sinal marcado aqui pode ter o resultado anunciado depois.
    Sem isso, o grupo recebia WIN/LOSS de entradas que nunca viu:
    a trava deixa uma operacao por vez, mas TODOS os sinais eram
    gravados no banco e conferidos pelo worker.
    """

    chave = _chave_aviso(par, entrada_em, sinal)

    if chave is not None:
        _AVISADOS_TG.add(chave)

        # Nao deixa a lista crescer sem fim numa execucao longa
        if len(_AVISADOS_TG) > _AVISADOS_TG_LIMITE:
            for velha in list(_AVISADOS_TG)[:100]:
                _AVISADOS_TG.discard(velha)

    if not _DB_PRONTO:
        return True

    try:
        with _db_lock:
            conexao = _conectar_db()
            conexao.execute(
                """
                UPDATE historico_sinais
                   SET avisado_tg = 1
                 WHERE par = ? AND entrada_em = ? AND sinal = ?
                """,
                (str(par), int(entrada_em), str(sinal)),
            )
            conexao.commit()
            conexao.close()
    except Exception:
        pass

    return True


_reserva_aviso_lock = threading.Lock()


def reservar_aviso_telegram(par, entrada_em, sinal):
    """Reserva o anúncio deste sinal ANTES de mandar.

    Só quem consegue a reserva manda. Mesmo que duas voltas do
    robô cheguem juntas no mesmo sinal, só uma manda — o mesmo
    sticker não cai duas vezes no grupo.
    """
    chave = _chave_aviso(par, entrada_em, sinal)
    if chave is None:
        return False

    with _reserva_aviso_lock:
        if chave in _AVISADOS_TG:
            return False

        if _DB_PRONTO:
            try:
                with _db_lock:
                    conexao = _conectar_db()
                    cursor = conexao.execute(
                        """
                        UPDATE historico_sinais
                           SET avisado_tg = 1
                         WHERE par = ? AND entrada_em = ? AND sinal = ?
                           AND COALESCE(avisado_tg, 0) = 0
                        """,
                        (str(par), int(entrada_em), str(sinal)),
                    )
                    conexao.commit()
                    mudou = cursor.rowcount
                    # A linha nem existe (banco falhou ao gravar o
                    # sinal)? Então vale a lista da memória.
                    existe = conexao.execute(
                        "SELECT 1 FROM historico_sinais WHERE par = ? AND entrada_em = ? AND sinal = ? LIMIT 1",
                        (str(par), int(entrada_em), str(sinal)),
                    ).fetchone()
                    conexao.close()
                if existe and mudou == 0:
                    return False
            except Exception:
                pass

        _AVISADOS_TG.add(chave)
        return True


def foi_avisado_telegram(par, entrada_em, sinal):
    """True so se a ENTRADA deste sinal foi ao grupo."""

    chave = _chave_aviso(par, entrada_em, sinal)

    if chave is not None and chave in _AVISADOS_TG:
        return True

    if not _DB_PRONTO:
        return False

    try:
        with _db_lock:
            conexao = _conectar_db()
            linha = conexao.execute(
                """
                SELECT avisado_tg FROM historico_sinais
                 WHERE par = ? AND entrada_em = ? AND sinal = ?
                 LIMIT 1
                """,
                (str(par), int(entrada_em), str(sinal)),
            ).fetchone()
            conexao.close()
        return bool(linha and linha["avisado_tg"])
    except Exception:
        return False


def estatistica_combinacao(par, sinal, forca):
    """Taxa histórica de uma combinação par + direção + força.

    Os registros mais recentes pesam o dobro, para o sistema
    acompanhar mudanças de mercado sem esquecer o passado.
    """

    vazio = {
        "amostra": 0,
        "wins": 0,
        "losses": 0,
        "taxa": None,
    }

    if not _DB_PRONTO:
        return vazio

    try:

        with _db_lock:

            conexao = _conectar_db()

            linhas = conexao.execute(
                """
                SELECT resultado FROM historico_sinais
                 WHERE par = ? AND sinal = ? AND forca = ?
                   AND resultado IN ('WIN', 'LOSS')
              ORDER BY id DESC
                 LIMIT ?
                """,
                (str(par), str(sinal), str(forca),
                 int(JANELA_HISTORICO)),
            ).fetchall()

            conexao.close()

    except Exception:

        return vazio

    if not linhas:
        return vazio

    wins = 0
    losses = 0
    peso_win = 0.0
    peso_total = 0.0

    for posicao, linha in enumerate(linhas):

        # As primeiras linhas são as mais novas (ORDER BY DESC).
        peso = 2.0 if posicao < RECENTES_PESO_DOBRO else 1.0

        peso_total += peso

        if linha["resultado"] == "WIN":
            wins += 1
            peso_win += peso
        else:
            losses += 1

    taxa = (peso_win / peso_total) * 100 if peso_total else None

    return {
        "amostra": wins + losses,
        "wins": wins,
        "losses": losses,
        "taxa": round(taxa, 1) if taxa is not None else None,
    }


def ajuste_historico(par, sinal, pontos_call, pontos_put):
    """Quanto o histórico reforça ou enfraquece esta direção.

    Devolve o ajuste em pontos (limitado por AJUSTE_MAXIMO),
    a estatística usada e se a combinação deve ser bloqueada.

    O ajuste NUNCA cria um sinal: ele é aplicado apenas depois
    que a análise técnica já confirmou uma direção.
    """

    forca = faixa_forca(pontos_call, pontos_put)

    est = estatistica_combinacao(par, sinal, forca)

    resposta = {
        "ajuste": 0,
        "bloquear": False,
        "forca": forca,
        "amostra": est["amostra"],
        "taxa": est["taxa"],
        "motivo": "SEM_AMOSTRA",
    }

    if est["amostra"] < MINIMO_AMOSTRA or est["taxa"] is None:
        return resposta

    taxa = est["taxa"]

    if taxa < TAXA_BLOQUEIO:
        resposta["ajuste"] = -AJUSTE_MAXIMO
        resposta["bloquear"] = True
        resposta["motivo"] = "HISTORICO_RUIM"
        return resposta

    if taxa < 50.0:
        resposta["ajuste"] = -1
        resposta["motivo"] = "HISTORICO_ABAIXO_DA_MEDIA"
        return resposta

    if taxa >= TAXA_REFORCO:
        resposta["ajuste"] = AJUSTE_MAXIMO
        resposta["motivo"] = "HISTORICO_BOM"
        return resposta

    resposta["motivo"] = "HISTORICO_NEUTRO"
    return resposta


# ============================================================
# CREDENCIAIS
# ============================================================

def obter_credenciais():

    email = os.getenv("IQ_EMAIL")
    password = os.getenv("IQ_PASSWORD")

    if not email:
        raise RuntimeError(
            "IQ_EMAIL não configurado no Render."
        )

    if not password:
        raise RuntimeError(
            "IQ_PASSWORD não configurado no Render."
        )

    return email, password


# ============================================================
# CONECTAR
# ============================================================

def invalidar_conexao():
    """Marca a conexão atual como inutilizável.

    check_connect() só olha se o socket está aberto. A sessão
    da IQ Option pode estar morta mesmo com o socket vivo — é
    aí que aparece o erro "get_candles need reconnect" em loop,
    porque conectar() continua devolvendo o mesmo cliente
    quebrado para sempre.

    Chamando isto após uma falha de busca, a próxima chamada é
    obrigada a abrir uma conexão nova.

    ------------------------------------------------------------
    POR QUE NÃO ESPERA PELO CADEADO
    ------------------------------------------------------------
    Antes era "with _lock:", que espera o tempo que for preciso.
    Isso derrubava o servidor inteiro, assim:

      1. conectar_com_timeout() estoura os 8s e abandona a thread
      2. a thread abandonada NÃO morre — fica pendurada dentro da
         biblioteca da corretora, ainda segurando o _lock
      3. chamamos invalidar_conexao() pra limpar a sessão
      4. ela para no "with _lock:" esperando um cadeado que nunca
         vai ser solto
      5. o gunicorn espera 30s, não recebe resposta, e mata o
         worker com SIGKILL
      6. nasce outro worker e tudo se repete

    O resultado era Internal Server Error e o serviço caindo em
    loop.

    Agora tentamos pegar o cadeado por 2 segundos. Se estiver
    preso, seguimos sem ele: a atribuição de None é uma operação
    única em Python, então fazê-la sem o cadeado não corrompe
    nada. O pior caso é uma conexão nova criada à toa — muito
    melhor que o servidor morrer.
    """

    global _iq

    pegou = _lock.acquire(timeout=2)

    # Preso há tempo demais: a thread dona travou. Troca o cadeado
    # pra o serviço voltar a funcionar em vez de ficar devolvendo
    # 503 até alguém reiniciar o servidor.
    if not pegou and _cadeado_travado():
        _abandonar_cadeado()
        pegou = _lock.acquire(timeout=2)

    try:
        _iq = None
    finally:
        if pegou:
            try:
                _lock.release()
            except RuntimeError:
                pass

    # Conexão nova = memória de velas nova (limpeza automática).
    try:
        limpar_cache_velas(tudo=True, motivo="conexão trocada")
    except Exception:
        pass

    if not pegou:
        print(
            "CONEXAO: cadeado ocupado — sessao invalidada mesmo assim."
        )


def conectar():

    global _iq
    global _ultima_conexao

    email, password = obter_credenciais()

    # ----------------------------------------------------------
    # PEGAR O CADEADO, OU RECONHECER QUE ELE ESTÁ PERDIDO
    # ----------------------------------------------------------
    # Espera 10s. Se não conseguir, olha HÁ QUANTO TEMPO ele está
    # preso: passando de CADEADO_PERDIDO_SEG, a thread que o segura
    # travou dentro da biblioteca e nunca vai soltar. Aí trocamos o
    # cadeado por um novo e tentamos de novo.
    #
    # Sem isso, uma única thread travada deixava o serviço inteiro
    # devolvendo 503 até o servidor reiniciar.
    global _lock, _lock_pego_em

    pegou = _lock.acquire(timeout=10)

    if not pegou and _cadeado_travado():
        _abandonar_cadeado()
        pegou = _lock.acquire(timeout=10)

    if not pegou:
        raise RuntimeError(
            "Já existe uma conexão em andamento com a corretora. "
            "Tente de novo em alguns segundos."
        )

    _lock_pego_em = time.time()

    # Guardado agora, porque _lock pode ser trocado por outro
    # pedido enquanto esta conexão roda. Soltar o cadeado NOVO
    # enquanto seguramos o VELHO liberaria dois donos ao mesmo
    # tempo.
    meu_cadeado = _lock

    try:

        # Tenta reutilizar a conexão existente
        if _iq is not None:

            try:

                if _iq.check_connect():

                    return _iq

            except Exception:

                _iq = None

        # Nova conexão
        cliente = IQ_Option(
            email,
            password
        )

        inicio = time.time()

        conectado, motivo = cliente.connect()

        duracao = round(
            time.time() - inicio,
            2
        )

        if not conectado:

            _iq = None

            raise RuntimeError(
                "Não foi possível conectar à IQ Option "
                f"após {duracao}s: {motivo}"
            )

        _iq = cliente

        _ultima_conexao = int(
            time.time()
        )

        return _iq

    finally:
        # Solta o cadeado que ESTE pedido pegou — não o global, que
        # pode ter sido trocado no meio do caminho por outro pedido
        # que deu este aqui como perdido.
        #
        # A marca de tempo só é zerada se ninguém trocou o cadeado:
        # se trocou, a marca já pertence a outra conexão.
        _lock_pego_em_meu = meu_cadeado is _lock
        try:
            meu_cadeado.release()
        except RuntimeError:
            # Já solto (cadeado abandonado): nada a fazer.
            pass
        if _lock_pego_em_meu:
            _lock_pego_em = 0


# ============================================================
# NORMALIZAR CANDLE
# ============================================================

def normalizar_candle(candle):

    return {
        "from": int(
            candle.get("from", 0)
        ),
        "to": int(
            candle.get("to", 0)
        ),
        "open": float(
            candle.get("open", 0)
        ),
        "high": float(
            candle.get(
                "max",
                candle.get(
                    "high",
                    0
                )
            )
        ),
        "low": float(
            candle.get(
                "min",
                candle.get(
                    "low",
                    0
                )
            )
        ),
        "close": float(
            candle.get(
                "close",
                0
            )
        ),
        "volume": float(
            candle.get(
                "volume",
                0
            )
        ),
    }


# ============================================================
# BUSCAR CANDLES
# ============================================================

# ============================================================
# MEMÓRIA DE VELAS FECHADAS (resultado RÁPIDO)
# ============================================================
# Toda busca de velas M1 que o robô faz para analisar os pares
# guarda aqui as velas que JÁ FECHARAM. Quando o painel pergunta
# "deu WIN ou LOSS?", a resposta sai daqui na hora, sem pedir
# de novo à corretora e sem esperar na fila das análises.
#
# Antes cada painel de cada aluno fazia uma consulta própria à
# corretora para a MESMA vela. Com muitos alunos, a fila crescia
# e o "Conferindo o resultado..." demorava muito.
# Vela fechada não muda mais, então guardar é seguro.
_velas_fechadas = {}
_velas_fechadas_lock = threading.Lock()

# FOLGA DEPOIS QUE A VELA FECHA
#
# Uma vela lida no segundo exato em que fecha pode vir com o
# preço de fechamento ainda incompleto — faltando os últimos
# negócios. Numa vela quase sem corpo, isso troca a cor: o
# robô via vermelha, o gráfico mostrava verde, e o resultado
# saía errado no grupo. Pior: ia para a memória e ficava lá.
#
# Agora a vela só conta como fechada 3 segundos depois.
FOLGA_FECHAMENTO = int(os.getenv("FOLGA_FECHAMENTO", "3"))


# ------------------------------------------------------------
# LIMPEZA AUTOMÁTICA DO CACHE DE VELAS
# ------------------------------------------------------------
# O resultado só precisa das velas dos últimos minutos (entrada,
# G1 e G2). Guardar horas de velas não ajuda em nada e, se uma
# vela errada entrar na memória, ela fica lá enganando o robô.
#
# Agora a memória guarda só os últimos CACHE_VELAS_MINUTOS
# (padrão 40) e é limpa sozinha:
#   - a cada volta do robô (3 em 3 minutos);
#   - quando a conexão com a corretora é trocada;
#   - quando uma vela nova não bate com a que já estava guardada
#     (aí apaga a memória daquele par e busca de novo).
CACHE_VELAS_MINUTOS = max(10, int(os.getenv("CACHE_VELAS_MINUTOS", "40")))

_velas_limpeza = {"ultima": 0.0, "apagadas": 0, "conflitos": 0}


def _mesmo_preco(a, b):
    """Duas leituras da MESMA vela fechada têm que ter o mesmo preço.
    Outro par teria outro preço (diferença muito maior que esta)."""
    try:
        a = float(a)
        b = float(b)
    except (TypeError, ValueError):
        return False
    return abs(a - b) <= max(1e-9, abs(b) * 0.0003)


def limpar_cache_velas(tudo=False, motivo=""):
    """Tira da memória as velas velhas (ou todas, com tudo=True)."""
    agora_ts = time.time()
    limite = agora_ts - CACHE_VELAS_MINUTOS * 60
    with _velas_fechadas_lock:
        if tudo:
            apagadas = len(_velas_fechadas)
            _velas_fechadas.clear()
        else:
            velhas = [k for k in _velas_fechadas if k[1] < limite]
            for chave in velhas:
                _velas_fechadas.pop(chave, None)
            apagadas = len(velhas)
        _velas_limpeza["ultima"] = agora_ts
        _velas_limpeza["apagadas"] += apagadas
    try:
        with _velas_recentes_lock:
            if tudo:
                _velas_recentes.clear()
            else:
                for chave in [k for k, (t, _) in _velas_recentes.items() if agora_ts - t > 120]:
                    _velas_recentes.pop(chave, None)
    except Exception:
        pass
    if tudo and motivo:
        print("CACHE: memória de velas limpa —", motivo, "(", apagadas, "velas )")
    return apagadas


def guardar_velas_fechadas(par, velas, agora_ts):
    """Guarda as velas que já fecharam. Devolve False se alguma
    vela NÃO BATE com a mesma vela já guardada (sinal de que veio
    de outro par): aí a memória do par é apagada e nada é guardado."""
    par = str(par or "").strip().upper()
    if not par or not velas:
        return True
    with _velas_fechadas_lock:
        # CONFERÊNCIA: a mesma vela fechada não muda de preço.
        for v in velas:
            ini = v.get("from")
            if not ini:
                continue
            antiga = _velas_fechadas.get((par, int(ini)))
            if antiga is not None and not (
                _mesmo_preco(antiga.get("open"), v.get("open"))
                and _mesmo_preco(antiga.get("close"), v.get("close"))
            ):
                for chave in [k for k in _velas_fechadas if k[0] == par]:
                    _velas_fechadas.pop(chave, None)
                _velas_limpeza["conflitos"] += 1
                print("CACHE:", par, "vela das", int(ini), "não bateu — memória do par apagada")
                return False
        for v in velas:
            ini = v.get("from")
            if ini and ini + 60 + FOLGA_FECHAMENTO <= agora_ts:
                _velas_fechadas[(par, int(ini))] = v
    # limpeza automática (no máximo a cada 60 s)
    if time.time() - _velas_limpeza["ultima"] > 60:
        try:
            limpar_cache_velas()
        except Exception:
            pass
    return True


def velas_da_memoria(par, inicio, quantas=3):
    """Devolve as velas [inicio, inicio+60, ...] que já fecharam,
    se TODAS as que já deviam ter fechado estiverem na memória.
    Senão devolve None (aí busca na corretora como antes)."""
    par = str(par or "").strip().upper()
    agora_ts = time.time()
    lista = []
    with _velas_fechadas_lock:
        for k in range(quantas):
            ini = inicio + k * 60
            if ini + 60 + FOLGA_FECHAMENTO > agora_ts:
                break                      # essa ainda não fechou: não precisa
            v = _velas_fechadas.get((par, ini))
            if v is None:
                return None
            lista.append(v)
    return lista or None


# ------------------------------------------------------------
# UM PEDIDO DE VELAS POR VEZ (as velas não se misturam mais)
# ------------------------------------------------------------
# A biblioteca da corretora guarda a resposta de get_candles num
# lugar SÓ. Quando o robô, o acompanhante, o Auditor e os painéis
# dos alunos pediam velas ao mesmo tempo, um pedido podia receber
# as velas de OUTRO PAR. Aí:
#   - o resultado (WIN/LOSS) era calculado com o preço errado;
#   - o sinal era analisado com o gráfico errado;
#   - a vela errada ainda ficava guardada na memória.
#
# Agora cada conexão tem um cadeado: um pedido de velas por vez.
# Se um pedido travar dentro da biblioteca, os próximos esperam
# no máximo o tempo deles e desistem; depois de 3 desistências o
# robô troca a conexão (e a conexão nova tem cadeado novo).
TRAVA_VELAS_ESPERA = max(3, int(os.getenv("TRAVA_VELAS_ESPERA", "15")))
_trava_velas_criar = threading.Lock()
_trava_velas_reserva = threading.Lock()


def _trava_velas_da_conexao(iq):
    trava = getattr(iq, "_dw_trava_velas", None)
    if trava is not None:
        return trava
    with _trava_velas_criar:
        trava = getattr(iq, "_dw_trava_velas", None)
        if trava is None:
            trava = threading.Lock()
            try:
                setattr(iq, "_dw_trava_velas", trava)
            except Exception:
                trava = _trava_velas_reserva
        return trava


def pedir_velas(iq, par, tf, quantidade, fim, prazo=None):
    """iq.get_candles, mas um pedido por vez nesta conexão."""
    trava = _trava_velas_da_conexao(iq)
    espera = TRAVA_VELAS_ESPERA if prazo is None else max(0.2, prazo - time.time())
    if not trava.acquire(timeout=espera):
        raise TimeoutError("fila de velas ocupada (" + str(par) + ")")
    try:
        # Quem pediu já desistiu? Então nem pergunta à corretora.
        if prazo is not None and time.time() > prazo:
            raise TimeoutError("pedido de velas vencido (" + str(par) + ")")
        return iq.get_candles(par, tf, quantidade, fim)
    finally:
        trava.release()


# CACHE CURTINHO (RAJADA)
# Quando vários alunos abrem o painel no mesmo minuto, todos pedem
# as mesmas velas. Com um pedido por vez, a fila cresceria. Então a
# MESMA busca feita há poucos segundos é reaproveitada — mas só se
# foi feita neste mesmo minuto, depois que a vela anterior fechou
# (assim nenhuma vela "pela metade" é usada como fechada).
CACHE_RAJADA_SEG = max(0, int(os.getenv("CACHE_RAJADA_SEG", "8")))
_velas_recentes = {}
_velas_recentes_lock = threading.Lock()


def _velas_da_rajada(par, tf, quantidade):
    if CACHE_RAJADA_SEG <= 0:
        return None
    agora_ts = time.time()
    with _velas_recentes_lock:
        item = _velas_recentes.get((par, tf))
    if not item:
        return None
    quando, lista = item
    if agora_ts - quando > CACHE_RAJADA_SEG:
        return None
    if int(quando // tf) != int(agora_ts // tf) or (quando % tf) < FOLGA_FECHAMENTO:
        return None
    if len(lista) < quantidade:
        return None
    return [dict(v) for v in lista[-quantidade:]]


def buscar_candles(
    iq,
    par,
    quantidade=CANDLE_COUNT,
    tf=None,
    prazo=None
):
    # tf = tamanho da vela em segundos (60 = M1, 300 = M5, 900 = M15).
    # Sem tf, continua M1 como sempre.
    par = str(par or "").strip().upper()
    tf_real = tf or TIMEFRAME

    pronto = _velas_da_rajada(par, tf_real, quantidade)
    if pronto is not None:
        return pronto

    try:

        timestamp = float(
            iq.get_server_timestamp()
        )

    except Exception:

        timestamp = 0

    # Relógio da corretora parado (conexão "meio morta")? Usa o do
    # servidor. Com o relógio velho a busca trazia velas antigas: o
    # G1 e o G2 "não existiam" e o resultado atrasava.
    agora_local = time.time()
    if not timestamp or abs(timestamp - agora_local) > 20:
        timestamp = agora_local
    timestamp = max(timestamp, agora_local)

    candles = pedir_velas(
        iq,
        par,
        tf_real,
        quantidade,
        int(timestamp),
        prazo=prazo
    )

    if not candles:

        return []

    resultado = []

    for candle in candles:

        try:

            resultado.append(
                normalizar_candle(
                    candle
                )
            )

        except Exception:

            continue

    resultado.sort(
        key=lambda item: item["from"]
    )

    # Guarda as velas M1 já fechadas (resultado rápido).
    # Se a busca NÃO BATE com a memória, desconfia dela: não usa.
    if tf_real == 60:
        bateu = True
        try:
            bateu = guardar_velas_fechadas(par, resultado, float(timestamp))
        except Exception:
            bateu = True
        if not bateu:
            raise RuntimeError("velas de " + par + " não conferem — buscando de novo")

    if resultado:
        with _velas_recentes_lock:
            _velas_recentes[(par, tf_real)] = (time.time(), [dict(v) for v in resultado])

    # BATIMENTO DE SAÚDE
    #
    # Toda vez que a corretora entrega velas de verdade, anota a
    # hora. É com isto que o vigia sabe se o robô está TRABALHANDO
    # — e não só "conectado" no papel.
    if resultado:
        globals()["_ultima_vela_recebida"] = time.time()

    return resultado


# ============================================================
# BUSCAR CANDLES COM TIMEOUT REAL (por thread)
# ============================================================
#
# Alguns pares podem fazer a biblioteca iqoptionapi travar
# internamente (ex: tentando reconectar sem sucesso). Isso pode
# derrubar o worker inteiro do Render, mesmo com try/except,
# porque o timeout do gunicorn mata o processo via sinal
# (SystemExit), que não é capturado por "except Exception".
#
# Rodando cada busca numa thread separada com timeout real,
# se um par travar, a gente simplesmente ABANDONA aquela thread
# (ela continua rodando sozinha em segundo plano, mas o pedido
# HTTP não fica preso esperando) e marca esse par como falho.

# POOL DE THREADS COM RECICLAGEM
#
# Quando a biblioteca da IQ Option trava, a thread é abandonada
# pelo timeout — mas ela NUNCA morre. Ela fica ocupando uma vaga
# do pool para sempre.
#
# Com o tempo as vagas acabam, toda busca passa a esperar por
# uma thread livre que nunca aparece, o gunicorn mata o worker
# e o serviço responde 502.
#
# A solução é contar as travadas e, ao passar do limite, jogar
# o pool fora e criar outro. As threads velhas continuam
# penduradas, mas não atrapalham mais ninguém.

MAX_WORKERS_POOL = 12

# Tempo máximo para conectar à corretora.
#
# A primeira conexão é lenta (login + handshake + lista de ativos)
# e passa de 8s com facilidade. Com o limite antigo o serviço
# nunca chegava a conectar: devolvia timeout em toda tentativa.
#
# As chamadas seguintes reaproveitam a sessão guardada e voltam a
# ser instantâneas — o custo dos 20s é de uma vez só.
#
# Teto de 25: o gunicorn mata o worker por volta dos 30 segundos.
CONEXAO_TIMEOUT = max(
    5,
    min(25, int(os.getenv("CONEXAO_TIMEOUT", "20")))
)

# Quantas threads podem ficar penduradas antes de reciclar.
#
# Era 6, e isso deixava o serviço no pior dos mundos: com 3 ou
# 4 threads travadas a conexão já engasgava, mas o socorro não
# entrava porque o limite não tinha sido atingido. O robô
# passava horas meio travado sem nunca se consertar.
#
# Com 3 o socorro chega antes de o aluno perceber.
LIMITE_THREADS_TRAVADAS = max(
    2,
    int(os.getenv("LIMITE_THREADS_TRAVADAS", "3"))
)

_executor_candles = concurrent.futures.ThreadPoolExecutor(
    max_workers=MAX_WORKERS_POOL
)

_threads_travadas = 0
_pool_lock = threading.Lock()


def registrar_thread_travada():
    """Conta uma thread abandonada e recicla o pool se preciso."""

    global _executor_candles
    global _threads_travadas

    with _pool_lock:

        _threads_travadas += 1

        if _threads_travadas < LIMITE_THREADS_TRAVADAS:
            return False

        antigo = _executor_candles

        _executor_candles = concurrent.futures.ThreadPoolExecutor(
            max_workers=MAX_WORKERS_POOL
        )

        _threads_travadas = 0

    # shutdown sem esperar: as threads travadas seguem
    # penduradas, mas o pool novo já está livre.
    try:
        antigo.shutdown(wait=False)
    except Exception:
        pass

    # Sessão nova também, já que a antiga é a causa provável.
    invalidar_conexao()

    return True

def conectar_com_timeout(timeout_segundos=None):
    """Conecta com limite de tempo.

    conectar() pode ficar pendurada dentro da biblioteca da
    corretora — em check_connect(), no handshake ou numa
    reconexão que nunca termina. Sem limite, a requisição
    inteira estoura o tempo do Render e volta 504, mesmo com
    o orçamento de tempo da busca de candles funcionando.

    Se estourar, a conexão é invalidada para a próxima
    tentativa começar do zero.

    ----------------------------------------------------------
    POR QUE O LIMITE SUBIU DE 8 PARA 20 SEGUNDOS
    ----------------------------------------------------------
    A PRIMEIRA conexão do dia é lenta: a biblioteca faz login,
    handshake e carrega a lista de ativos da corretora. Isso
    passa de 8 segundos com facilidade, e o serviço devolvia
    "Conexao com a corretora demorou mais de 8s" para sempre —
    nunca chegava a conectar.

    Uma vez conectado, a sessão fica guardada e as chamadas
    seguintes reaproveitam: aí voltam a ser instantâneas. Ou
    seja, os 20s custam caro uma vez só.

    Vinte e não mais porque o gunicorn mata o worker por volta
    dos 30. Com 20 aqui e o orçamento de candles medindo o que
    sobra (TETO_RESPOSTA), a soma continua cabendo.

    Dá pra regular sem mexer no código: CONEXAO_TIMEOUT no
    Render.
    """

    if timeout_segundos is None:
        timeout_segundos = CONEXAO_TIMEOUT

    # No freio: nem tenta. Cada tentativa nesse estado só deixaria
    # mais uma thread pendurada e mais um pedido na corretora.
    if _no_freio():
        falta = int(_freio_ate - time.time())
        raise RuntimeError(
            "A corretora recusou várias conexões seguidas. "
            f"Nova tentativa em {falta}s."
        )

    # Cadeado travado por uma thread morta? Limpa ANTES de tentar.
    #
    # Sem isto, a primeira tentativa depois do descanso gastava os
    # 10s de espera pelo cadeado e sobrava pouco tempo para a
    # conexão em si — então falhava mesmo com a corretora já
    # funcionando, e o freio ligava de novo. Ficava preso num
    # ciclo que nunca se recuperava.
    if _cadeado_travado():
        _abandonar_cadeado()

    futuro = _executor_candles.submit(conectar)

    try:

        resultado = futuro.result(timeout=timeout_segundos)
        _registrar_sucesso_conexao()
        return resultado

    except concurrent.futures.TimeoutError:

        _registrar_falha_conexao(
            "Tempo esgotado: a corretora nao respondeu em "
            + str(timeout_segundos) + "s."
        )
        invalidar_conexao()
        registrar_thread_travada()

        raise TimeoutError(
            "Conexao com a corretora demorou mais de "
            f"{timeout_segundos}s e foi abandonada."
        )

    except Exception as erro:

        # Falha que não foi de tempo (credencial recusada, rede
        # caída). Conta igual: o que importa é que não conectou.
        _registrar_falha_conexao(str(erro))
        raise


def buscar_candles_com_timeout(
    iq,
    par,
    quantidade=CANDLE_COUNT,
    timeout_segundos=15,
    tf=None
):

    future = _executor_candles.submit(
        buscar_candles,
        iq,
        par,
        quantidade,
        tf,
        time.time() + timeout_segundos
    )

    try:

        return future.result(
            timeout=timeout_segundos
        )

    except concurrent.futures.TimeoutError:

        registrar_thread_travada()

        raise TimeoutError(
            f"Busca de candles para {par} "
            f"demorou mais de {timeout_segundos}s "
            "e foi abandonada."
        )


# ============================================================
# EMA
# ============================================================

def calcular_ema(
    valores,
    periodo
):

    if len(valores) < periodo:

        return None

    ema = sum(
        valores[:periodo]
    ) / periodo

    multiplicador = (
        2 / (periodo + 1)
    )

    for valor in valores[periodo:]:

        ema = (
            (valor - ema)
            * multiplicador
        ) + ema

    return round(
        ema,
        6
    )


# ============================================================
# RSI
# ============================================================

def calcular_rsi(
    valores,
    periodo=14
):

    if len(valores) < periodo + 1:

        return None

    ganhos = []
    perdas = []

    for i in range(
        1,
        len(valores)
    ):

        diferenca = (
            valores[i]
            - valores[i - 1]
        )

        if diferenca > 0:

            ganhos.append(
                diferenca
            )

            perdas.append(0)

        elif diferenca < 0:

            ganhos.append(0)

            perdas.append(
                abs(diferenca)
            )

        else:

            ganhos.append(0)
            perdas.append(0)

    ganho_medio = (
        sum(ganhos[:periodo])
        / periodo
    )

    perda_media = (
        sum(perdas[:periodo])
        / periodo
    )

    for i in range(
        periodo,
        len(ganhos)
    ):

        ganho_medio = (
            (
                ganho_medio
                * (periodo - 1)
            )
            + ganhos[i]
        ) / periodo

        perda_media = (
            (
                perda_media
                * (periodo - 1)
            )
            + perdas[i]
        ) / periodo

    if perda_media == 0:

        if ganho_medio == 0:

            return 50.0

        return 100.0

    rs = (
        ganho_medio
        / perda_media
    )

    rsi = 100 - (
        100 / (1 + rs)
    )

    return round(
        rsi,
        2
    )


# ============================================================
# PIVÔ
# ============================================================

def calcular_pivo(candles):

    if len(candles) < 2:

        return None

    candle = candles[-2]

    pivo = (
        candle["high"]
        + candle["low"]
        + candle["close"]
    ) / 3

    return round(
        pivo,
        6
    )


# ============================================================
# FIBONACCI (retração dentro da tendência)
# ============================================================
#
# Ideia: numa tendência de ALTA, o preço não sobe em linha
# reta. Ele sobe, recua um pouco e sobe de novo. Fibonacci
# mede QUANTO ele recuou do último movimento.
#
#   0%     = topo do movimento
#   38,2%  \
#   50,0%   > zona boa para entrar a favor da tendência
#   61,8%  /
#   100%   = fundo do movimento
#
# Recuo pequeno demais (menos de 23,6%): ainda não recuou,
# entrar aqui é comprar no topo.
#
# Recuo grande demais (mais de 78,6%): não foi recuo, foi
# reversão. A tendência provavelmente acabou.
#
# A zona entre 38,2% e 61,8% é a clássica "zona de ouro".
# ============================================================

JANELA_FIBO = 30

FIBO_ZONA_INICIO = 0.382
FIBO_ZONA_FIM = 0.618
FIBO_LIMITE_REVERSAO = 0.786


def analisar_fibonacci(candles, tendencia):

    vazio = {
        "na_zona": False,
        "nivel": None,
        "texto": "SEM DADOS",
    }

    if not candles or len(candles) < JANELA_FIBO:
        return vazio

    if tendencia not in ("ALTA", "BAIXA"):

        return {
            "na_zona": False,
            "nivel": None,
            "texto": "SEM TENDÊNCIA",
        }

    janela = candles[-JANELA_FIBO:]

    topo = max(c["high"] for c in janela)
    fundo = min(c["low"] for c in janela)

    amplitude = topo - fundo

    if amplitude <= 0:
        return vazio

    preco = candles[-1]["close"]

    if tendencia == "ALTA":

        # Quanto o preço recuou a partir do topo.
        recuo = (topo - preco) / amplitude

    else:

        # Quanto o preço subiu a partir do fundo.
        recuo = (preco - fundo) / amplitude

    percentual = round(recuo * 100, 1)

    if recuo > FIBO_LIMITE_REVERSAO:

        return {
            "na_zona": False,
            "nivel": percentual,
            "texto": "RECUO FUNDO " + str(percentual) + "%",
        }

    if FIBO_ZONA_INICIO <= recuo <= FIBO_ZONA_FIM:

        return {
            "na_zona": True,
            "nivel": percentual,
            "texto": "ZONA OURO " + str(percentual) + "%",
        }

    return {
        "na_zona": False,
        "nivel": percentual,
        "texto": "FORA DA ZONA " + str(percentual) + "%",
    }


# ============================================================
# TENDÊNCIA
# ============================================================

def analisar_tendencia(
    preco,
    ema21,
    ema50
):

    if (
        ema21 is None
        or ema50 is None
    ):

        return "NEUTRA"

    if (
        preco > ema21
        and ema21 > ema50
    ):

        return "ALTA"

    if (
        preco < ema21
        and ema21 < ema50
    ):

        return "BAIXA"

    return "NEUTRA"


# ============================================================
# ROMPIMENTO
# ============================================================

def analisar_rompimento(
    candles,
    preco
):

    if len(candles) < 6:

        return {
            "direcao": "NEUTRO",
            "rompimento": False,
            "resistencia": None,
            "suporte": None,
        }

    anteriores = candles[-6:-1]

    resistencia = max(
        candle["high"]
        for candle in anteriores
    )

    suporte = min(
        candle["low"]
        for candle in anteriores
    )

    if preco > resistencia:

        return {
            "direcao": "ALTA",
            "rompimento": True,
            "resistencia": round(
                resistencia,
                6
            ),
            "suporte": round(
                suporte,
                6
            ),
        }

    if preco < suporte:

        return {
            "direcao": "BAIXA",
            "rompimento": True,
            "resistencia": round(
                resistencia,
                6
            ),
            "suporte": round(
                suporte,
                6
            ),
        }

    return {
        "direcao": "NEUTRO",
        "rompimento": False,
        "resistencia": round(
            resistencia,
            6
        ),
        "suporte": round(
            suporte,
            6
        ),
    }


# ============================================================
# PULLBACK
# ============================================================

def analisar_pullback(
    candles,
    ema21,
    tendencia
):

    if (
        ema21 is None
        or len(candles) < 3
    ):

        return {
            "direcao": "NEUTRO",
            "pullback": False,
        }

    anterior = candles[-2]
    atual = candles[-1]

    tolerancia = abs(
        ema21
    ) * 0.0005

    if tendencia == "ALTA":

        tocou_media = (
            anterior["low"]
            <= ema21 + tolerancia
        )

        voltou_acima = (
            atual["close"]
            > ema21
        )

        if (
            tocou_media
            and voltou_acima
        ):

            return {
                "direcao": "ALTA",
                "pullback": True,
            }

    if tendencia == "BAIXA":

        tocou_media = (
            anterior["high"]
            >= ema21 - tolerancia
        )

        voltou_abaixo = (
            atual["close"]
            < ema21
        )

        if (
            tocou_media
            and voltou_abaixo
        ):

            return {
                "direcao": "BAIXA",
                "pullback": True,
            }

    return {
        "direcao": "NEUTRO",
        "pullback": False,
    }


# ============================================================
# MHI
# ============================================================

def analisar_mhi(candles):

    if len(candles) < 5:

        return {
            "direcao": "NEUTRO",
            "altas": 0,
            "baixas": 0,
        }

    # Os candles já chegam aqui sem a vela em formação
    # (descartada em analisar_sinal). Ainda assim, filtramos
    # de novo por segurança, caso a função seja chamada
    # isoladamente em outro ponto do código.
    fechados = descartar_vela_aberta(candles)

    if len(fechados) < 5:

        return {
            "direcao": "NEUTRO",
            "altas": 0,
            "baixas": 0,
        }

    ultimas = fechados[-5:]

    altas = 0
    baixas = 0

    for candle in ultimas:

        if candle["close"] > candle["open"]:

            altas += 1

        elif candle["close"] < candle["open"]:

            baixas += 1

    # MHI contrarian
    if baixas > altas:

        direcao = "CALL"

    elif altas > baixas:

        direcao = "PUT"

    else:

        direcao = "NEUTRO"

    return {
        "direcao": direcao,
        "altas": altas,
        "baixas": baixas,
    }


# ============================================================
# ANÁLISE COMPLETA
# ============================================================

def descartar_vela_aberta(candles, tf=None):
    """Remove do fim da lista qualquer candle que ainda não
    fechou.

    A API da IQ Option devolve a vela EM FORMAÇÃO como último
    item. Se ela for usada, os indicadores leem um close que
    ainda vai mudar — na prática um valor quase igual ao open.
    Isso distorce EMA, RSI, MHI e Fibonacci de uma só vez.

    Regra: um candle só é considerado fechado quando
    from + TIMEFRAME <= agora.
    """

    if not candles:
        return []

    try:
        agora = int(time.time())
    except Exception:
        return candles

    fechados = [
        c for c in candles
        if c.get("from", 0) + (tf or TIMEFRAME) <= agora
    ]

    return fechados


def analisar_sinal(candles, par=None, tf=None):
    """Analisa os candles e devolve o sinal.

    O parâmetro `par` é opcional e serve só para consultar o
    histórico daquela combinação. Sem ele, a função se comporta
    exatamente como antes, sem aprendizado.
    """

    # SEMPRE descartar a vela aberta antes de qualquer cálculo.
    tf = tf or TIMEFRAME
    candles = descartar_vela_aberta(candles, tf)

    if len(candles) < 50:

        # ATENÇÃO: este retorno precisa ter TODAS as chaves que
        # as rotas leem. Se faltar uma, o Flask levanta KeyError
        # e a requisição inteira devolve 500 — derrubando todos
        # os pares do grupo, não só este.
        return {
            "sinal": "AGUARDANDO",
            "status": "POUCOS DADOS",
            "confianca": 0,
            "hora": "--:--",
            "expira_em": None,
            "entrada_em": None,
            "entrada": "--:--",
            "preco": None,
            "rsi": None,
            "mm": "--",
            "pivo": "--",
            "ema21": None,
            "ema50": None,
            "tendencia": "NEUTRA",
            "rompimento": "NÃO",
            "pullback": "NÃO",
            "fibo": "SEM DADOS",
            "fibo_nivel": None,
            "mhi": {
                "direcao": "NEUTRO",
                "altas": 0,
                "baixas": 0,
            },
            "pontos_call": 0,
            "pontos_put": 0,
            "ajuste_historico_call": 0,
            "ajuste_historico_put": 0,
            "taxa_historica": None,
            "amostra_historica": 0,
            "qualidade_sinal": "AGUARDANDO",
            "motivo_filtro": "POUCOS_DADOS",
            "validade": "1 minuto",
        }

    # --------------------------------------------------------
    # DADO VELHO = MERCADO FECHADO
    # --------------------------------------------------------
    #
    # Quando a bolsa fecha, a corretora continua devolvendo os
    # candles do último pregão. Sem esta checagem o robô analisa
    # um candle de horas atrás como se fosse agora, gera um
    # sinal impossível de operar e ainda suja a estatística.
    #
    # Regra: o último candle fechado precisa ser recente. Em M1,
    # no máximo 3 minutos de atraso.

    # Em M5/M15 a última vela FECHADA pode ter até 1 vela de idade.
    ATRASO_MAXIMO = 180 if tf == TIMEFRAME else tf + 180

    atraso = int(time.time()) - candles[-1]["to"]

    if atraso > ATRASO_MAXIMO:

        minutos = atraso // 60

        return {
            "sinal": "AGUARDANDO",
            "status": "MERCADO FECHADO",
            "confianca": 0,
            "hora": datetime.fromtimestamp(
                candles[-1]["from"],
                tz=FUSO_BR,
            ).strftime("%H:%M"),
            "expira_em": None,
            "entrada_em": None,
            "entrada": "--:--",
            "preco": round(candles[-1]["close"], 6),
            "rsi": None,
            "mm": "--",
            "pivo": "--",
            "ema21": None,
            "ema50": None,
            "tendencia": "NEUTRA",
            "rompimento": "NÃO",
            "pullback": "NÃO",
            "fibo": "SEM DADOS",
            "fibo_nivel": None,
            "mhi": {
                "direcao": "NEUTRO",
                "altas": 0,
                "baixas": 0,
            },
            "pontos_call": 0,
            "pontos_put": 0,
            "ajuste_historico_call": 0,
            "ajuste_historico_put": 0,
            "taxa_historica": None,
            "amostra_historica": 0,
            "confirmacoes_call": [],
            "confirmacoes_put": [],
            "qualidade_sinal": "AGUARDANDO",
            "motivo_filtro": "MERCADO_FECHADO",
            "validade": "1 minuto",
            "estrategia": ESTRATEGIA,
            "aviso": (
                "Ultimo candle tem "
                + str(minutos)
                + " min de atraso. Mercado provavelmente fechado."
            ),
        }

    fechamentos = [
        candle["close"]
        for candle in candles
    ]

    preco = fechamentos[-1]

    ema21 = calcular_ema(
        fechamentos,
        21
    )

    ema50 = calcular_ema(
        fechamentos,
        50
    )

    rsi = calcular_rsi(
        fechamentos,
        14
    )

    tendencia = analisar_tendencia(
        preco,
        ema21,
        ema50
    )

    rompimento = analisar_rompimento(
        candles,
        preco
    )

    pullback = analisar_pullback(
        candles,
        ema21,
        tendencia
    )

    mhi = analisar_mhi(
        candles
    )

    fibo = analisar_fibonacci(
        candles,
        tendencia
    )

    pivo = calcular_pivo(
        candles
    )

    pontos_call = 0
    pontos_put = 0

    # --------------------------------------------------------
    # TENDÊNCIA
    # --------------------------------------------------------

    if tendencia == "ALTA":

        pontos_call += 2

    elif tendencia == "BAIXA":

        pontos_put += 2

    # --------------------------------------------------------
    # RSI
    # --------------------------------------------------------

    if rsi is not None:

        if (
            tendencia == "ALTA"
            and 50 <= rsi <= 70
        ):

            pontos_call += 1

        elif (
            tendencia == "BAIXA"
            and 30 <= rsi <= 50
        ):

            pontos_put += 1

    # --------------------------------------------------------
    # ROMPIMENTO
    # --------------------------------------------------------

    if (
        rompimento["rompimento"]
        and rompimento["direcao"] == "ALTA"
    ):

        pontos_call += 2

    elif (
        rompimento["rompimento"]
        and rompimento["direcao"] == "BAIXA"
    ):

        pontos_put += 2

    # --------------------------------------------------------
    # PULLBACK
    # --------------------------------------------------------

    if pullback["pullback"]:

        if (
            pullback["direcao"]
            == "ALTA"
        ):

            pontos_call += 2

        elif (
            pullback["direcao"]
            == "BAIXA"
        ):

            pontos_put += 2

    # --------------------------------------------------------
    # MHI
    # --------------------------------------------------------

    if mhi["direcao"] == "CALL":

        pontos_call += 1

    elif mhi["direcao"] == "PUT":

        pontos_put += 1

    # --------------------------------------------------------
    # FIBONACCI
    # --------------------------------------------------------
    #
    # Vale 2 pontos, e só pontua A FAVOR da tendência. Ele não
    # cria sinal sozinho: reforça a entrada quando o preço
    # recuou até a zona de ouro e está pronto para retomar.

    if fibo["na_zona"]:

        if tendencia == "ALTA":

            pontos_call += 2

        elif tendencia == "BAIXA":

            pontos_put += 2

    # --------------------------------------------------------
    # SINAL
    # --------------------------------------------------------

    sinal = "AGUARDANDO"

    status = "SEM CONFIRMAÇÃO"

    confianca = 0

    # Definidos lá em cima, perto das outras configurações,
    # para poderem ser ajustados pelo Render sem mexer aqui.
    # Worker (Telegram) usa o filtro do grupo; o site, o dele.
    if _chamada_do_worker():
        PONTUACAO_MINIMA = PONTUACAO_MINIMA_PADRAO
        DIFERENCA_MINIMA = DIFERENCA_MINIMA_PADRAO
    else:
        PONTUACAO_MINIMA = PONTUACAO_MINIMA_SITE
        DIFERENCA_MINIMA = DIFERENCA_MINIMA_SITE

    # --------------------------------------------------------
    # DECISÃO TÉCNICA (base, sem histórico)
    # --------------------------------------------------------
    #
    # O histórico NÃO participa desta etapa. Ele só entra
    # depois, para reforçar ou enfraquecer uma direção que a
    # análise técnica já confirmou. Assim o aprendizado nunca
    # cria um CALL ou PUT sozinho.

    direcao_base = None

    if (
        pontos_call >= PONTUACAO_MINIMA
        and pontos_call - pontos_put >= DIFERENCA_MINIMA
    ):
        direcao_base = "CALL"

    elif (
        pontos_put >= PONTUACAO_MINIMA
        and pontos_put - pontos_call >= DIFERENCA_MINIMA
    ):
        direcao_base = "PUT"

    # --------------------------------------------------------
    # AJUSTE PELO HISTÓRICO
    # --------------------------------------------------------

    ajuste_call = 0
    ajuste_put = 0
    taxa_historica = None
    amostra_historica = 0
    motivo_filtro = "SEM_CONFIRMACAO_TECNICA"

    if direcao_base and par:

        try:
            info = ajuste_historico(
                par,
                direcao_base,
                pontos_call,
                pontos_put,
            )
        except Exception:
            info = {
                "ajuste": 0,
                "bloquear": False,
                "amostra": 0,
                "taxa": None,
                "motivo": "ERRO_HISTORICO",
            }

        taxa_historica = info.get("taxa")
        amostra_historica = info.get("amostra", 0)
        motivo_filtro = info.get("motivo", "SEM_AMOSTRA")

        if direcao_base == "CALL":
            ajuste_call = info.get("ajuste", 0)
        else:
            ajuste_put = info.get("ajuste", 0)

        if info.get("bloquear"):

            # Combinação com histórico ruim e amostra
            # suficiente: melhor não operar do que operar mal.
            direcao_base = None
            status = "AGUARDE — HISTÓRICO DESFAVORÁVEL"
            motivo_filtro = "BLOQUEADO_HISTORICO_RUIM"

    # Pontuação final, já com o ajuste aplicado.
    pontos_call_final = max(0, pontos_call + ajuste_call)
    pontos_put_final = max(0, pontos_put + ajuste_put)

    # --------------------------------------------------------
    # CONFIRMAÇÃO FINAL
    # --------------------------------------------------------

    if direcao_base == "CALL":

        # O ajuste negativo pode derrubar um sinal fraco.
        if (
            pontos_call_final >= PONTUACAO_MINIMA
            and pontos_call_final - pontos_put_final
            >= DIFERENCA_MINIMA
        ):

            sinal = "CALL"
            status = "CONFIRMAÇÃO DE ALTA"

            # NÃO é probabilidade de acerto. É apenas a soma
            # técnica dos indicadores que concordaram.
            confianca = pontos_call_final

        else:
            status = "AGUARDE — ENFRAQUECIDO PELO HISTÓRICO"
            motivo_filtro = "ENFRAQUECIDO_PELO_HISTORICO"

    elif direcao_base == "PUT":

        if (
            pontos_put_final >= PONTUACAO_MINIMA
            and pontos_put_final - pontos_call_final
            >= DIFERENCA_MINIMA
        ):

            sinal = "PUT"
            status = "CONFIRMAÇÃO DE BAIXA"

            confianca = pontos_put_final

        else:
            status = "AGUARDE — ENFRAQUECIDO PELO HISTÓRICO"
            motivo_filtro = "ENFRAQUECIDO_PELO_HISTORICO"

    # --------------------------------------------------------
    # FILTRO "MUITO FORTE" (diferença de 7+ pontos)
    # --------------------------------------------------------
    #
    # No histórico real (dez/2026) os sinais MUITO_FORTE acertaram
    # MENOS que os FORTE: 44% (132 sinais) contra 51% (453).
    # Quando TUDO aponta para o mesmo lado, o preço muitas vezes já
    # andou demais e volta. Por isso esses sinais não são enviados.
    # Para voltar como era: BLOQUEAR_MUITO_FORTE=0 no Render.
    #
    # CONTA SÓ OS PONTOS DOS INDICADORES (17/12/2026)
    # Antes contava os pontos JÁ com o bônus do histórico. Um par
    # com histórico BOM ganhava +2: 6x0 virava 8x0 e era bloqueado
    # como "esticado". Com histórico RUIM já era bloqueado também.
    # Resultado: quando os pares do Forex juntaram amostra, quase
    # nenhum sinal passava e o grupo ficou parado das 22h às 23h46.
    # O bônus do histórico não estica preço nenhum: fica de fora.
    if (
        BLOQUEAR_MUITO_FORTE
        and sinal in ("CALL", "PUT")
        and abs(pontos_call - pontos_put) >= 7
    ):
        sinal = "AGUARDANDO"
        status = "AGUARDE — PREÇO ESTICADO DEMAIS"
        motivo_filtro = "BLOQUEADO_MUITO_FORTE"
        confianca = 0

    if sinal in ("CALL", "PUT"):
        motivo_filtro = "APROVADO"

    # Classificação de qualidade — descritiva, não é promessa.
    if sinal in ("CALL", "PUT"):

        diferenca_final = abs(
            pontos_call_final - pontos_put_final
        )

        if diferenca_final >= 7:
            qualidade_sinal = "ALTA"
        elif diferenca_final >= 5:
            qualidade_sinal = "MEDIA"
        else:
            qualidade_sinal = "BAIXA"

    else:
        qualidade_sinal = "AGUARDANDO"

    # --------------------------------------------------------
    # MM
    # --------------------------------------------------------

    if (
        ema21 is not None
        and ema50 is not None
    ):

        if ema21 > ema50:

            mm = "EMA21 > EMA50"

        elif ema21 < ema50:

            mm = "EMA21 < EMA50"

        else:

            mm = "NEUTRA"

    else:

        mm = "--"

    # --------------------------------------------------------
    # PIVÔ / EVENTO
    # --------------------------------------------------------

    if rompimento["rompimento"]:

        pivo_status = (
            "ROMPIMENTO "
            + rompimento["direcao"]
        )

    elif pullback["pullback"]:

        pivo_status = (
            "PULLBACK "
            + pullback["direcao"]
        )

    else:

        pivo_status = pivo

    # --------------------------------------------------------
    # HORA
    # --------------------------------------------------------

    if candles:

        hora = datetime.fromtimestamp(
            candles[-1]["from"],
            tz=FUSO_BR,
        ).strftime(
            "%H:%M"
        )

        # LINHA DO TEMPO OFICIAL (candle M1)
        #
        #   candles[-1] já é um candle FECHADO, porque a vela
        #   em formação foi descartada no início da função.
        #
        #   analisado : from        -> from + 60
        #   entrada   : from + 60   -> from + 120
        #
        #   O resultado WIN/LOSS é conferido usando EXATAMENTE
        #   o candle de entrada (from + 60), comparando o open
        #   com o close dele. Nunca o candle seguinte.

        # Fechamento do candle analisado. É também o instante
        # em que o candle de entrada ABRE.
        expira_em = candles[-1]["to"]

        # Início do candle de ENTRADA, em UNIX. É esta a chave
        # que o front-end usa para o contador e para conferir
        # o resultado.
        entrada_em = candles[-1]["from"] + tf

        entrada = datetime.fromtimestamp(
            entrada_em,
            tz=FUSO_BR,
        ).strftime(
            "%H:%M"
        )

    else:

        hora = "--:--"

        expira_em = None

        entrada_em = None

        entrada = "--:--"

    # --------------------------------------------------------
    # RESULTADO
    # --------------------------------------------------------

    return {

        "sinal": sinal,

        "status": status,

        "confianca": confianca,

        "hora": hora,

        "expira_em": expira_em,

        "entrada_em": entrada_em,

        "entrada": entrada,

        "preco": round(
            preco,
            6
        ),

        "rsi": rsi,

        "mm": mm,

        "pivo": pivo_status,

        "ema21": ema21,

        "ema50": ema50,

        "tendencia": tendencia,

        "rompimento": (
            rompimento["direcao"]
            if rompimento["rompimento"]
            else "NÃO"
        ),

        "pullback": (
            "SIM"
            if pullback["pullback"]
            else "NÃO"
        ),

        "mhi": mhi,

        "fibo": fibo["texto"],

        "fibo_nivel": fibo["nivel"],

        "pontos_call":
            pontos_call_final,

        "pontos_put":
            pontos_put_final,

        # Pontuação técnica pura, antes do histórico.
        "pontos_call_base":
            pontos_call,

        "pontos_put_base":
            pontos_put,

        "ajuste_historico_call":
            ajuste_call,

        "ajuste_historico_put":
            ajuste_put,

        # Frequência histórica desta combinação. NÃO é
        # probabilidade garantida do próximo sinal.
        "taxa_historica":
            taxa_historica,

        "amostra_historica":
            amostra_historica,

        "qualidade_sinal":
            qualidade_sinal,

        "motivo_filtro":
            motivo_filtro,

        "validade":
            "1 minuto",

        "estrategia":
            ESTRATEGIA,

        "aviso":
            "Análise educacional. "
            "Não garante resultado.",

    }


# ============================================================
# HOME
# ============================================================

@app.get("/")
def inicio():

    return jsonify({

        "ok": True,

        "servico":
            "Academy Trading - IQ Option Candles",

        "somente_dados":
            True,

        "operacao":
            False,

        "timeframe":
            "M1",

        "validade_teste":
            "1 minuto",

        "estrategia":
            ESTRATEGIA,

        "conexao":
            "persistente",

    })


# ============================================================
# HEALTH
# ============================================================

@app.get("/health")
def health():

    global _iq

    conectado = False

    if _iq is not None:

        try:

            conectado = bool(
                _iq.check_connect()
            )

        except Exception:

            conectado = False

    return jsonify({

        "ok": True,

        "servico":
            "iq-option-candles",

        "iq_conectada":
            conectado,

        # Quantas tentativas seguidas falharam. Zero = tudo bem.
        "falhas_seguidas":
            _falhas_seguidas,

        # Segundos até voltar a tentar. Zero = não está no freio.
        "descansando_seg":
            max(0, int(_freio_ate - time.time())),

        # Versão do Python. Serve pra conferir num relance se o
        # .python-version pegou — foi uma troca automática do
        # Render que já derrubou este serviço uma vez.
        "python":
            sys.version.split()[0],

        "timestamp":
            int(time.time()),

    })


# ============================================================
# LISTAR ATIVOS DISPONÍVEIS
# ============================================================
#
# Devolve os nomes EXATOS dos ativos que a corretora está
# oferecendo agora, já separados por tipo. Serve para descobrir
# como cada ação se chama de verdade (APPLE? APPLE-OTC?) sem
# precisar adivinhar par por par.
#
# Uso:  /ativos            -> tudo que está aberto
#       /ativos?filtro=app -> só os que contêm "app" no nome
# ============================================================

@app.get("/ativos")
def listar_ativos():

    filtro = (
        request.args.get("filtro", "")
        .strip()
        .upper()
    )

    try:

        iq = conectar_com_timeout()

        # get_all_open_time() pode ficar 30s parada dentro da
        # biblioteca esperando a lista de opções digitais. Isso
        # estoura o limite do gunicorn e MATA o worker, o que
        # derruba também o painel de forex que estava saudável.
        #
        # Rodando numa thread com timeout curto, se travar a
        # gente abandona a thread e responde normalmente.
        # A biblioteca leva cerca de 30s nesta chamada
        # (ERROR: get_digital_underlying_list_data late 30 sec),
        # e o gunicorn mata o worker se a resposta demorar demais.
        #
        # Em vez de jogar a busca fora quando estoura o tempo, a
        # gente GUARDA a thread. Ela continua rodando sozinha; na
        # proxima chamada o resultado ja esta pronto e sai na hora.
        global _ativos_futuro

        if _ativos_futuro is None or _ativos_futuro.done():
            if _ativos_futuro is not None and _ativos_futuro.done():
                try:
                    todos = _ativos_futuro.result(timeout=1)
                    _ativos_futuro = None
                    raise _AtivosProntos(todos)
                except _AtivosProntos:
                    raise
                except Exception:
                    pass
            _ativos_futuro = _executor_candles.submit(
                iq.get_all_open_time
            )

        futuro = _ativos_futuro

        todos = futuro.result(timeout=ATIVOS_TIMEOUT)

        _ativos_futuro = None

    except _AtivosProntos as pronto:

        todos = pronto.dados

    except concurrent.futures.TimeoutError:

        return jsonify({
            "ok": False,
            "etapa": "listagem",
            "erro": (
                f"A corretora demorou mais de {ATIVOS_TIMEOUT}s. "
                "A busca continua rodando aqui — espere uns 20 "
                "segundos e abra esta pagina de novo, que a lista "
                "sai na hora."
            ),
        }), 200

    except Exception as erro:

        invalidar_conexao()

        return jsonify({
            "ok": False,
            "etapa": "conexao",
            "erro": str(erro)[:200],
        }), 200

    # A partir daqui, tudo dentro de try: a estrutura devolvida
    # pela biblioteca varia entre versões, e um formato
    # inesperado não pode virar Internal Server Error.

    try:

        abertos = {}
        total = 0

        if isinstance(todos, dict):

            for tipo, ativos in todos.items():

                if not isinstance(ativos, dict):
                    continue

                nomes = []

                for nome, info in ativos.items():

                    aberto = False

                    if isinstance(info, dict):
                        aberto = bool(info.get("open"))
                    else:
                        aberto = bool(info)

                    if not aberto:
                        continue

                    texto = str(nome)

                    if filtro and filtro not in texto.upper():
                        continue

                    nomes.append(texto)

                if nomes:
                    abertos[str(tipo)] = sorted(nomes)
                    total += len(nomes)

        return jsonify({
            "ok": True,
            "dica": (
                "Use estes nomes exatos nas listas "
                "PARES, PARES_FOREX, PARES_ACOES ou "
                "PARES_ACOES do app.py."
            ),
            "filtro": filtro or None,
            "total_abertos": total,
            "abertos": abertos,
        })

    except Exception as erro:

        return jsonify({
            "ok": False,
            "etapa": "leitura da lista",
            "erro": str(erro)[:200],
            "tipo_recebido": type(todos).__name__,
        }), 200


# ============================================================
# HISTÓRICO E APRENDIZADO
# ============================================================
#
# Mostra o que o sistema aprendeu até agora. Útil para conferir
# se o filtro está bloqueando alguma combinação e por quê.
#
# Uso:  /historico              -> resumo por combinação
#       /historico?par=EURUSD-OTC
# ============================================================

@app.get("/historico")
def ver_historico():

    if not _DB_PRONTO:

        return jsonify({
            "ok": False,
            "erro": (
                "Banco de histórico indisponível "
                "(disco somente leitura?)."
            ),
        }), 200

    par_filtro = (
        request.args.get("par", "")
        .strip()
        .upper()
    )

    try:

        with _db_lock:

            conexao = _conectar_db()

            if par_filtro:
                linhas = conexao.execute(
                    """
                    SELECT par, sinal, forca,
                           COUNT(*) AS total,
                           SUM(resultado = 'WIN') AS wins,
                           SUM(resultado = 'LOSS') AS losses
                      FROM historico_sinais
                     WHERE resultado IN ('WIN','LOSS')
                       AND par = ?
                  GROUP BY par, sinal, forca
                  ORDER BY total DESC
                    """,
                    (par_filtro,),
                ).fetchall()
            else:
                linhas = conexao.execute(
                    """
                    SELECT par, sinal, forca,
                           COUNT(*) AS total,
                           SUM(resultado = 'WIN') AS wins,
                           SUM(resultado = 'LOSS') AS losses
                      FROM historico_sinais
                     WHERE resultado IN ('WIN','LOSS')
                  GROUP BY par, sinal, forca
                  ORDER BY total DESC
                    """
                ).fetchall()

            pendentes = conexao.execute(
                """
                SELECT COUNT(*) AS n FROM historico_sinais
                 WHERE resultado IS NULL
                """
            ).fetchone()

            conexao.close()

    except Exception as erro:

        return jsonify({
            "ok": False,
            "erro": str(erro)[:200],
        }), 200

    combinacoes = []

    for linha in linhas:

        total = linha["total"] or 0
        wins = linha["wins"] or 0

        taxa = round((wins / total) * 100, 1) if total else None

        combinacoes.append({
            "par": linha["par"],
            "sinal": linha["sinal"],
            "forca": linha["forca"],
            "amostra": total,
            "wins": wins,
            "losses": linha["losses"] or 0,
            "taxa": taxa,
            "influencia": (
                "sem amostra suficiente"
                if total < MINIMO_AMOSTRA
                else "bloqueia"
                if taxa is not None and taxa < TAXA_BLOQUEIO
                else "reforça"
                if taxa is not None and taxa >= TAXA_REFORCO
                else "neutra"
            ),
        })

    return jsonify({
        "ok": True,
        "aviso": (
            "Taxa histórica é frequência do passado, "
            "não probabilidade garantida do próximo sinal."
        ),
        "regras": {
            "minimo_amostra": MINIMO_AMOSTRA,
            "taxa_bloqueio": TAXA_BLOQUEIO,
            "taxa_reforco": TAXA_REFORCO,
            "ajuste_maximo": AJUSTE_MAXIMO,
            "janela": JANELA_HISTORICO,
        },
        "aguardando_resultado": (
            pendentes["n"] if pendentes else 0
        ),
        "combinacoes": combinacoes,
    })


# ============================================================
# TAXA REAL — QUANTO O ROBÔ ACERTA DE VERDADE, POR PAR
# ============================================================
#
# Página simples para o produtor acompanhar, sem precisar ler
# JSON. Mostra, por par, nos últimos N dias:
#
#   SEM GALE  -> só a vela de entrada (coluna "resultado").
#                É ESTA que diz se a estratégia ganha dinheiro.
#                Empate com pagamento de 86%: 53,8%.
#   COM GALE  -> o que o grupo viu, até o G2 ("resultado_final").
#                Parece melhor, mas cada LOSS custa quase 8
#                entradas. Empate: ~90%.
#
# Duas tabelas: só o que FOI AO GRUPO, e todos os sinais (inclui
# os que só apareceram no painel do site).
#
# Só lê o banco. Não conecta na corretora, não manda nada.
#
# Uso: /taxa-real            -> últimos 7 dias
#      /taxa-real?dias=30    -> últimos 30 dias (máximo 90)
#      /taxa-real?json=1     -> os mesmos dados em JSON
# ============================================================

TAXA_EMPATE_SEM_GALE = 53.8
TAXA_EMPATE_COM_GALE = 90.0
TAXA_AMOSTRA_MINIMA = 30


def _taxa_por_par(desde, so_grupo):
    """Linhas por par: total, wins/losses sem gale e com gale."""

    filtro_grupo = "AND avisado_tg = 1" if so_grupo else ""

    with _db_lock:
        conexao = _conectar_db()
        linhas = conexao.execute(
            f"""
            SELECT par,
                   SUM(resultado = 'WIN')        AS w1,
                   SUM(resultado = 'LOSS')       AS l1,
                   SUM(resultado_final = 'WIN')  AS wf,
                   SUM(resultado_final = 'LOSS') AS lf
              FROM historico_sinais
             WHERE entrada_em >= ?
               AND resultado IN ('WIN', 'LOSS')
               {filtro_grupo}
          GROUP BY par
            """,
            (int(desde),),
        ).fetchall()
        conexao.close()

    saida = []

    for linha in linhas:

        w1 = int(linha["w1"] or 0)
        l1 = int(linha["l1"] or 0)
        wf = int(linha["wf"] or 0)
        lf = int(linha["lf"] or 0)

        n1 = w1 + l1
        nf = wf + lf

        saida.append({
            "par": str(linha["par"]),
            "nome": nome_bonito(linha["par"]),
            "operacoes": n1,
            "win_sem_gale": w1,
            "loss_sem_gale": l1,
            "taxa_sem_gale": round(100 * w1 / n1, 1) if n1 else None,
            "operacoes_com_gale": nf,
            "win_com_gale": wf,
            "loss_com_gale": lf,
            "taxa_com_gale": round(100 * wf / nf, 1) if nf else None,
        })

    saida.sort(key=lambda item: item["operacoes"], reverse=True)

    # Linha de TOTAL no fim.
    if saida:
        w1 = sum(i["win_sem_gale"] for i in saida)
        l1 = sum(i["loss_sem_gale"] for i in saida)
        wf = sum(i["win_com_gale"] for i in saida)
        lf = sum(i["loss_com_gale"] for i in saida)
        saida.append({
            "par": "TOTAL",
            "nome": "TOTAL",
            "operacoes": w1 + l1,
            "win_sem_gale": w1,
            "loss_sem_gale": l1,
            "taxa_sem_gale": round(100 * w1 / (w1 + l1), 1) if (w1 + l1) else None,
            "operacoes_com_gale": wf + lf,
            "win_com_gale": wf,
            "loss_com_gale": lf,
            "taxa_com_gale": round(100 * wf / (wf + lf), 1) if (wf + lf) else None,
        })

    return saida


@app.get("/taxa-real")
def taxa_real():

    import html as _html

    try:
        dias = int(request.args.get("dias", "7"))
    except (TypeError, ValueError):
        dias = 7
    dias = max(1, min(90, dias))

    desde = int(time.time()) - dias * 86400

    if not _DB_PRONTO:
        return jsonify({"ok": False, "erro": "Banco de histórico indisponível."}), 200

    try:
        grupo = _taxa_por_par(desde, so_grupo=True)
        todos = _taxa_por_par(desde, so_grupo=False)
    except Exception as erro:
        return jsonify({"ok": False, "erro": str(erro)[:200]}), 200

    if request.args.get("json") == "1":
        return jsonify({
            "ok": True,
            "dias": dias,
            "empate_sem_gale": TAXA_EMPATE_SEM_GALE,
            "empate_com_gale": TAXA_EMPATE_COM_GALE,
            "amostra_minima": TAXA_AMOSTRA_MINIMA,
            "grupo": grupo,
            "todos": todos,
            "aviso": "Frequência do passado. Não é garantia de resultado futuro.",
        })

    def _celula_taxa(taxa, empate, n):
        if taxa is None:
            return "<td class='num'>--</td>"
        if n < TAXA_AMOSTRA_MINIMA:
            classe = "pouco"
        elif taxa >= empate:
            classe = "bom"
        else:
            classe = "ruim"
        return f"<td class='num {classe}'>{taxa:.1f}%</td>"

    def _tabela(titulo, explica, linhas):
        partes = [f"<h2>{_html.escape(titulo)}</h2>",
                  f"<p class='explica'>{_html.escape(explica)}</p>"]
        if not linhas:
            partes.append("<p class='vazio'>Nenhuma operação com resultado neste período.</p>")
            return "".join(partes)
        partes.append(
            "<table><thead><tr>"
            "<th>Par</th><th class='num'>Ops</th>"
            "<th class='num'>Sem gale</th><th class='num'>W / L</th>"
            "<th class='num'>Com gale</th><th class='num'>W / L</th>"
            "</tr></thead><tbody>"
        )
        for item in linhas:
            total = item["par"] == "TOTAL"
            partes.append("<tr class='total'>" if total else "<tr>")
            nome = item["nome"]
            if not total and nome != item["par"]:
                nome = nome + " <span class='tec'>" + _html.escape(item["par"]) + "</span>"
            else:
                nome = _html.escape(nome)
            partes.append(f"<td>{nome}</td>")
            partes.append(f"<td class='num'>{item['operacoes']}</td>")
            partes.append(_celula_taxa(item["taxa_sem_gale"], TAXA_EMPATE_SEM_GALE, item["operacoes"]))
            partes.append(f"<td class='num wl'>{item['win_sem_gale']} / {item['loss_sem_gale']}</td>")
            partes.append(_celula_taxa(item["taxa_com_gale"], TAXA_EMPATE_COM_GALE, item["operacoes_com_gale"]))
            partes.append(f"<td class='num wl'>{item['win_com_gale']} / {item['loss_com_gale']}</td>")
            partes.append("</tr>")
        partes.append("</tbody></table>")
        return "".join(partes)

    botoes = "".join(
        f"<a class='botao{' ativo' if d == dias else ''}' href='/taxa-real?dias={d}'>{d} dias</a>"
        for d in (1, 7, 30, 90)
    )

    css = """
body{margin:0;padding:24px 16px 64px;background:#fbfbfa;color:#15202b;
  font:16px/1.5 -apple-system,"Segoe UI",Roboto,sans-serif}
.wrap{max-width:760px;margin:0 auto}
h1{font-size:26px;margin:0 0 4px;font-weight:650}
h2{font-size:19px;margin:32px 0 2px;font-weight:620}
.quando,.explica{color:#6b7883;margin:0 0 12px;font-size:15px}
.botoes{margin:16px 0 8px}
a.botao{display:inline-block;margin:0 8px 8px 0;padding:8px 14px;border-radius:6px;
  border:1px solid #c8d0d6;color:#15202b;text-decoration:none;font-size:15px;background:#fff}
a.botao.ativo{background:#15202b;color:#fff;border-color:#15202b}
table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}
th{text-align:left;font-size:13px;color:#6b7883;font-weight:600;padding:6px 8px;
  border-bottom:1px solid #c8d0d6}
td{padding:7px 8px;border-top:1px solid #ebe9e5}
.num{text-align:right}
.wl{color:#6b7883;font-size:14px}
.tec{color:#6b7883;font-size:12px;margin-left:4px}
.bom{color:#0f7b3f;font-weight:640}
.ruim{color:#b3261e;font-weight:640}
.pouco{color:#a8740a}
tr.total td{border-top:2px solid #15202b;font-weight:650}
.legenda{margin:24px 0 0;padding:12px 14px;background:#f1f0ec;border-radius:6px;font-size:14px}
.vazio{color:#6b7883}
"""

    partes = [
        "<!doctype html><html lang='pt-BR'><head><meta charset='utf-8'>",
        "<meta name='viewport' content='width=device-width,initial-scale=1'>",
        "<title>Taxa real do robô</title><style>", css, "</style></head>",
        "<body><div class='wrap'>",
        "<h1>Taxa real do robô</h1>",
        "<p class='quando'>Últimos ", str(dias), " dia(s) · gerado em ",
        datetime.now(tz=FUSO_BR).strftime("%d/%m %H:%M"), "</p>",
        "<p class='botoes'>", botoes, "</p>",
        _tabela(
            "O que foi ao grupo",
            "Só os sinais que saíram no Telegram. É o resultado que o aluno viveu.",
            grupo,
        ),
        _tabela(
            "Todos os sinais",
            "Inclui os que só apareceram no painel do site. Amostra maior, mede a estratégia.",
            todos,
        ),
        "<p class='legenda'>",
        f"<b>Sem gale</b>: só a vela de entrada. Empate com pagamento de 86% = "
        f"<b>{TAXA_EMPATE_SEM_GALE:.1f}%</b>. É esta que diz se a estratégia ganha dinheiro.<br>",
        f"<b>Com gale</b>: até o G2, o que o grupo viu. Cada LOSS custa quase 8 entradas, "
        f"por isso o empate sobe para <b>~{TAXA_EMPATE_COM_GALE:.0f}%</b>.<br>",
        "<span class='bom'>Verde</span>: acima do empate. ",
        "<span class='ruim'>Vermelho</span>: abaixo. ",
        f"<span class='pouco'>Amarelo</span>: menos de {TAXA_AMOSTRA_MINIMA} operações, "
        "ainda não dá para confiar.<br><br>",
        "Frequência do passado. Não é garantia de resultado futuro.",
        "</p></div></body></html>",
    ]

    return "".join(partes)


# ============================================================
# VELAS ANTIGAS (só leitura, para TESTAR estratégias)
# ============================================================
#
# Devolve muitas velas M1 do passado de um par (até 20000), em
# lotes de 1000 pedidos à corretora andando para trás no tempo.
# Serve para testar indicadores novos (Fibonacci, toque no
# pavio etc.) em milhares de velas ANTES de ligar no robô.
# Não grava nada, não manda nada ao Telegram, não mexe em sinal.
#
# Uso: /velas-antigas/EURUSD-OTC?n=3000
# Resposta: velas = [[from, open, close, low, high], ...]
# ============================================================

# ------------------------------------------------------------
# VELAS ANTIGAS (Laboratório e testes) — SEM MISTURAR PEDIDOS
# ------------------------------------------------------------
# A biblioteca da corretora guarda a resposta de get_candles num
# lugar SÓ, para todos. Quando dois pedidos rodam ao mesmo tempo
# (o Laboratório busca 3 pares juntos, e o robô busca os dele),
# um pode receber as velas do outro. Foi isso que deixou o
# Laboratório com 1.000 ou 2.000 velas em vez de 6.000, com
# buracos e com pedaços de dias errados.
#
# Agora:
#   1. um pedido de velas antigas por vez (cadeado próprio);
#   2. cada lote de 1.000 é conferido com uma busca pequena
#      separada, no mesmo horário: as duas têm que bater. Se não
#      batem, uma delas veio de outro pedido: busca de novo
#      (até 3 vezes);
#   3. quando não tem buraco entre um lote e o seguinte, o
#      fechamento da última vela tem que ser quase igual à
#      abertura da próxima (outro par teria outro preço).
#   Buraco de verdade (mercado fechado no fim de semana) passa,
#   porque as duas buscas mostram o mesmo buraco.

_lock_velas_antigas = threading.Lock()


def _lote_normalizado(lote):
    velas = {}
    for c in lote or []:
        try:
            v = normalizar_candle(c)
        except Exception:
            continue
        if v["from"] > 0:
            velas[v["from"]] = [v["from"], v["open"], v["close"], v["low"], v["high"]]
    return [velas[k] for k in sorted(velas)]


def _lote_confere(iq, par, lote, fim, tem_vela_aberta, tf=60):
    """Busca pequena separada no mesmo horário: tem que bater com o lote."""
    if len(lote) < 50 or lote[-1][0] > fim + tf:
        return False
    confere = _lote_normalizado(pedir_velas(iq, par, tf, 5, fim))
    if not confere or confere[-1][0] != lote[-1][0]:
        return False
    mapa = {v[0]: v[2] for v in lote}
    fechadas = confere[:-1] if tem_vela_aberta else confere
    return bool(fechadas) and all(mapa.get(v[0]) == v[2] for v in fechadas)


def _lote_encaixa(lote, seguinte, tf=60):
    """Sem buraco entre os lotes, o preço tem que continuar o mesmo."""
    if not seguinte or seguinte[0][0] - lote[-1][0] != tf:
        return True
    fecha, abre = lote[-1][2], seguinte[0][1]
    if fecha <= 0 or abre <= 0:
        return False
    return abs(fecha - abre) / abre <= 0.002


def _buscar_velas_antigas(iq, par, quantas, tf=60):
    velas = []
    try:
        fim = int(iq.get_server_timestamp())
    except Exception:
        fim = int(time.time())

    with _lock_velas_antigas:

        for numero in range(24):

            if len(velas) >= quantas:
                break

            lote = []
            for tentativa in range(3):
                lote = _lote_normalizado(pedir_velas(iq, par, tf, 1000, fim))
                if _lote_confere(iq, par, lote, fim, numero == 0, tf) and _lote_encaixa(lote, velas, tf):
                    break
                print("VELAS-ANTIGAS:", par, "lote", numero, "não bateu, buscando de novo")
                time.sleep(0.4)
                lote = []

            if not lote:
                break

            # junta sem repetir vela
            if velas:
                lote = [v for v in lote if v[0] < velas[0][0]]
                if not lote:
                    break
            velas = lote + velas
            fim = velas[0][0] - 1

    return velas[-quantas:]


@app.get("/velas-antigas/<par>")
def velas_antigas(par):

    par = par.strip().upper()

    if not _par_conhecido(par):
        return jsonify({"ok": False, "par": par, "erro": "par desconhecido"}), 400

    try:
        quantas = max(100, min(20000, int(request.args.get("n", "2000"))))
    except Exception:
        quantas = 2000

    # tf em segundos: 60 = M1 (padrão), 300 = M5, 900 = M15
    try:
        tf = int(request.args.get("tf", "60"))
    except Exception:
        tf = 60
    if tf not in (60, 300, 900):
        tf = 60

    try:
        iq = conectar_com_timeout()
        futuro = _executor_candles.submit(_buscar_velas_antigas, iq, par, quantas, tf)
        velas = futuro.result(timeout=80)
    except Exception as erro:
        return jsonify({"ok": False, "erro": str(erro)[:200]}), 200

    return jsonify({
        "ok": True,
        "par": par,
        "timeframe": "M" + str(tf // 60),
        "quantidade": len(velas),
        "velas": velas,
    })


# ============================================================
# TESTE SILENCIOSO — LINHA HORIZONTAL + PAVIO (não manda nada)
# ============================================================
#
# Estratégia candidata (backtest de 16/11/2026, 8 pares OTC):
#   - linha horizontal: topo/fundo das últimas 120 velas onde o
#     preço tocou 3 vezes ou mais (tolerância 0,1 ATR);
#   - a vela fecha com pavio >= 2x o corpo tocando a linha e
#     fecha de volta  -> aposta na REVERSÃO na vela seguinte.
#   Backtest: 57,1% (217) e, em 10 dias novos, 53,7% (661).
#   Empate com payout 86% = 53,8%. Por isso: TESTE AO VIVO antes
#   de virar sinal.
#
# Esta rota só CONTA, a partir de TESTE_LINHA_INICIO, usando as
# velas reais da corretora. Não grava, não manda no Telegram,
# não muda nenhum sinal. Uso: /teste-linha
# ============================================================

TESTE_LINHA_INICIO = int(os.getenv("TESTE_LINHA_INICIO", "1794816000"))  # 16/11/2026 05:00
_teste_linha_cache = {"quando": 0, "dados": None}


def _avaliar_linha_horizontal(velas, inicio):
    n = len(velas)
    t = [int(v[0]) for v in velas]
    o = [v[1] for v in velas]; c = [v[2] for v in velas]
    lo = [v[3] for v in velas]; hi = [v[4] for v in velas]
    cor = [(1 if c[i] > o[i] else -1 if c[i] < o[i] else 0) for i in range(n)]
    topo = [False] * n; fundo = [False] * n
    for i in range(2, n - 2):
        topo[i] = hi[i] >= max(hi[i - 2:i + 3])
        fundo[i] = lo[i] <= min(lo[i - 2:i + 3])
    conta = {"sinais": 0, "win": 0, "loss": 0, "empate": 0,
             "win_2": 0, "loss_2": 0, "ultimos": []}
    for i in range(130, n - 1):
        if t[i] < inicio:
            continue
        if t[i + 1] - t[i - 125] != 126 * 60:
            continue
        faixas = [hi[k] - lo[k] for k in range(i - 14, i)]
        atr = sum(faixas) / 14.0
        if atr <= 0:
            continue
        corpo = abs(c[i] - o[i]) or atr * 0.05
        pb = min(o[i], c[i]) - lo[i]
        pc = hi[i] - max(o[i], c[i])
        tol = atr * 0.1
        ini, fim = i - 120, i - 3
        aposta = 0
        if pc >= 2 * corpo:
            niveis = [hi[k] for k in range(ini, fim) if topo[k]]
            for L in niveis:
                if abs(hi[i] - L) <= tol and c[i] < L and sum(1 for x in niveis if abs(x - L) <= tol) >= 3:
                    aposta = -1
                    break
        if not aposta and pb >= 2 * corpo:
            niveis = [lo[k] for k in range(ini, fim) if fundo[k]]
            for L in niveis:
                if abs(lo[i] - L) <= tol and c[i] > L and sum(1 for x in niveis if abs(x - L) <= tol) >= 3:
                    aposta = 1
                    break
        if not aposta:
            continue
        conta["sinais"] += 1
        r1 = cor[i + 1]
        if r1 == 0:
            conta["empate"] += 1; res = "EMPATE"
        elif r1 == aposta:
            conta["win"] += 1; res = "WIN"
        else:
            conta["loss"] += 1; res = "LOSS"
        if i + 2 < n and t[i + 2] - t[i + 1] == 60 and cor[i + 2] != 0:
            if cor[i + 2] == aposta:
                conta["win_2"] += 1
            else:
                conta["loss_2"] += 1
        conta["ultimos"].append([
            datetime.fromtimestamp(t[i + 1], tz=FUSO_BR).strftime("%d/%m %H:%M"),
            "CALL" if aposta == 1 else "PUT", res,
        ])
    conta["ultimos"] = conta["ultimos"][-10:]
    return conta


@app.get("/teste-linha")
def teste_linha():

    if _teste_linha_cache["dados"] and time.time() - _teste_linha_cache["quando"] < 300:
        return jsonify(_teste_linha_cache["dados"])

    quantas = int((time.time() - TESTE_LINHA_INICIO) / 60) + 140
    quantas = max(200, min(20000, quantas))

    por_par = {}
    soma = {"sinais": 0, "win": 0, "loss": 0, "empate": 0, "win_2": 0, "loss_2": 0}

    try:
        iq = conectar_com_timeout()
    except Exception as erro:
        return jsonify({"ok": False, "erro": str(erro)[:200]}), 200

    for par in PARES:
        try:
            futuro = _executor_candles.submit(_buscar_velas_antigas, iq, par, quantas)
            velas = futuro.result(timeout=40)
            r = _avaliar_linha_horizontal(velas, TESTE_LINHA_INICIO)
        except Exception as erro:
            por_par[par] = {"erro": str(erro)[:120]}
            continue
        por_par[par] = r
        for k in soma:
            soma[k] += r[k]

    decididos = soma["win"] + soma["loss"]
    taxa = round(100 * soma["win"] / decididos, 1) if decididos else None
    dec2 = soma["win_2"] + soma["loss_2"]
    taxa2 = round(100 * soma["win_2"] / dec2, 1) if dec2 else None

    if taxa is None:
        resumo = "Ainda sem sinais desde o começo do teste."
    else:
        resumo = (
            f"{soma['sinais']} sinais desde o começo. Vela seguinte: {taxa}% "
            f"({soma['win']} WIN x {soma['loss']} LOSS). Empate do payout 86% = 53,8%. "
            + ("ACIMA do empate." if taxa >= 53.8 else "ABAIXO do empate.")
            + " Precisa de 300+ sinais para confiar."
        )

    dados = {
        "ok": True,
        "teste": "linha horizontal (3 toques, 120 velas) + pavio 2x -> reversão na vela seguinte",
        "comecou_em": datetime.fromtimestamp(TESTE_LINHA_INICIO, tz=FUSO_BR).strftime("%d/%m/%Y %H:%M"),
        "resumo": resumo,
        "taxa_vela_seguinte": taxa,
        "taxa_1_vela_depois": taxa2,
        "total": soma,
        "por_par": por_par,
        "aviso": "Só conta. Não manda sinal e não mexe no grupo.",
    }
    _teste_linha_cache["quando"] = time.time()
    _teste_linha_cache["dados"] = dados
    return jsonify(dados)


# ============================================================
# TESTE SILENCIOSO — CANDIDATOS DO FOREX (não manda nada)
# ============================================================
#
# Backtest de 16/11/2026 em 8 pares Forex (mercado aberto, M1,
# 27/10 a 16/11, 160 mil velas). Três candidatas:
#   corvos   : 3 velas vermelhas seguidas, cada uma fecha mais baixo,
#              corpo >= metade da faixa média das 14 velas anteriores
#              -> CALL na vela seguinte. Backtest: 54,1% (1597).
#   pavio_m5 : vela de 5 min; no 3º minuto o preço andou >= 2x a faixa
#              média (14 velas M1) desde a abertura -> entra CONTRA,
#              expira no fim da vela de 5 min (2 min). Backtest: 53,8% (3633).
#   ema1450  : EMA14 cruza a EMA50 com as EMAs 5/10/20/50 em ordem a
#              favor do cruzamento -> CONTRA na vela seguinte.
#              Backtest: 53,5% (647).
#   Empate com payout 86% = 53,8%. Testei mais de 250 jeitos, então
#   alguns passam por sorte: por isso TESTE AO VIVO antes de virar sinal.
#
# Só CONTA, a partir de TESTE_FOREX_INICIO, com as velas reais da
# corretora. Não grava, não manda no Telegram, não muda nenhum sinal.
# A conta roda em segundo plano (8 pares podem demorar); a rota mostra
# o último resultado. Uso: /teste-forex
# ============================================================

TESTE_FOREX_INICIO = int(os.getenv("TESTE_FOREX_INICIO", "1794823200"))  # 16/11/2026 07:00
TESTE_FOREX_PARES = ["EURUSD", "EURGBP", "EURJPY", "GBPJPY", "GBPUSD", "NZDUSD", "USDCHF", "USDJPY"]
TESTE_FOREX_NOMES = {
    "corvos": "3 corvos -> CALL (vela seguinte, 1 min)",
    "pavio_m5": "pega pavio M5: 3º minuto, movimento forte -> contra (expira no fim da vela de 5 min)",
    "ema1450": "EMA 14/50 cruza + EMAs 5/10/20/50 a favor -> contra (vela seguinte)",
}
_teste_forex_cache = {"quando": 0, "dados": None, "rodando": False}


def _ema_lista(valores, periodo):
    a = 2.0 / (periodo + 1)
    saida = [valores[0]]
    for x in valores[1:]:
        saida.append(a * x + (1 - a) * saida[-1])
    return saida


def _avaliar_candidatos_forex(velas, inicio):
    n = len(velas)
    t = [int(v[0]) for v in velas]
    o = [v[1] for v in velas]; c = [v[2] for v in velas]
    lo = [v[3] for v in velas]; hi = [v[4] for v in velas]
    cor = [(1 if c[i] > o[i] else -1 if c[i] < o[i] else 0) for i in range(n)]
    faixa = [hi[i] - lo[i] for i in range(n)]
    corpo = [abs(c[i] - o[i]) for i in range(n)]
    conta = {k: {"sinais": 0, "win": 0, "loss": 0, "empate": 0, "win_2": 0, "loss_2": 0, "ultimos": []}
             for k in TESTE_FOREX_NOMES}

    def marca(nome, aposta, i_entrada, resultado, resultado_2=None):
        k = conta[nome]
        k["sinais"] += 1
        if resultado == 0:
            k["empate"] += 1; txt = "EMPATE"
        elif resultado == aposta:
            k["win"] += 1; txt = "WIN"
        else:
            k["loss"] += 1; txt = "LOSS"
        if resultado_2:
            if resultado_2 == aposta:
                k["win_2"] += 1
            else:
                k["loss_2"] += 1
        k["ultimos"].append([
            t[i_entrada],
            datetime.fromtimestamp(t[i_entrada], tz=FUSO_BR).strftime("%d/%m %H:%M"),
            "CALL" if aposta == 1 else "PUT", txt,
        ])

    # velas seguidas sem buraco até cada vela (para as médias aquecerem)
    seguidas = [0] * n
    for i in range(1, n):
        seguidas[i] = seguidas[i - 1] + 1 if t[i] - t[i - 1] == 60 else 0
    e = {p: _ema_lista(c, p) for p in (5, 10, 14, 20, 50)} if n else {}

    def sinal(x):
        return 1 if x > 0 else -1 if x < 0 else 0

    for i in range(20, n - 1):
        if t[i] < inicio or t[i + 1] - t[i] != 60:
            continue
        r2 = cor[i + 2] if i + 2 < n and t[i + 2] - t[i + 1] == 60 else 0

        # 3 corvos -> CALL
        if t[i] - t[i - 16] == 16 * 60:
            media = sum(faixa[i - 14:i]) / 14.0
            if (media > 0 and faixa[i] > 0 and cor[i - 2] == cor[i - 1] == cor[i] == -1
                    and c[i] < c[i - 1] < c[i - 2] and min(corpo[i - 2], corpo[i - 1], corpo[i]) >= 0.5 * media):
                marca("corvos", 1, i + 1, cor[i + 1], r2)

        # EMA 14/50 cruza com 5/10/20/50 a favor -> contra
        if seguidas[i] >= 400:
            est = sinal(e[14][i] - e[50][i]); est_ant = sinal(e[14][i - 1] - e[50][i - 1])
            if est != 0 and est != est_ant:
                a5, a10, a20, a50 = e[5][i], e[10][i], e[20][i], e[50][i]
                ordem = 1 if a5 > a10 > a20 > a50 else -1 if a5 < a10 < a20 < a50 else 0
                if ordem == est:
                    marca("ema1450", -est, i + 1, cor[i + 1], r2)

    # pega pavio M5: começo de cada vela de 5 min
    for i in range(14, n - 4):
        if t[i] < inicio or t[i] % 300 != 0 or t[i + 4] - t[i] != 240 or t[i] - t[i - 14] != 14 * 60:
            continue
        media = sum(faixa[i - 14:i]) / 14.0
        entrada = c[i + 2]; mov = entrada - o[i]; fecha5 = c[i + 4]
        if media <= 0 or mov == 0 or abs(mov) < 2 * media:
            continue
        aposta = -sinal(mov)
        marca("pavio_m5", aposta, i + 3, sinal(fecha5 - entrada))

    for k in conta.values():
        k["ultimos"] = k["ultimos"][-10:]
    return conta


def _calcular_teste_forex():
    try:
        quantas = int((time.time() - TESTE_FOREX_INICIO) / 60) + 600
        quantas = max(700, min(20000, quantas))
        iq = conectar_com_timeout()
        soma = {k: {"sinais": 0, "win": 0, "loss": 0, "empate": 0, "win_2": 0, "loss_2": 0} for k in TESTE_FOREX_NOMES}
        ultimos = {k: [] for k in TESTE_FOREX_NOMES}
        por_par = {}
        for par in TESTE_FOREX_PARES:
            try:
                futuro = _executor_candles.submit(_buscar_velas_antigas, iq, par, quantas)
                velas = futuro.result(timeout=60)
                r = _avaliar_candidatos_forex(velas, TESTE_FOREX_INICIO)
            except Exception as erro:
                por_par[par] = {"erro": str(erro)[:120]}
                continue
            por_par[par] = {k: {x: r[k][x] for x in ("sinais", "win", "loss", "empate")} for k in r}
            for k in r:
                for x in ("sinais", "win", "loss", "empate", "win_2", "loss_2"):
                    soma[k][x] += r[k][x]
                ultimos[k] = sorted(ultimos[k] + [[u[0], par] + u[1:] for u in r[k]["ultimos"]])[-10:]

        candidatas = {}
        for k, s in soma.items():
            dec = s["win"] + s["loss"]; dec2 = s["win_2"] + s["loss_2"]
            taxa = round(100 * s["win"] / dec, 1) if dec else None
            taxa2 = round(100 * s["win_2"] / dec2, 1) if dec2 else None
            if taxa is None:
                resumo = "Ainda sem sinais desde o começo do teste."
            else:
                resumo = (f"{s['sinais']} sinais. Resultado: {taxa}% ({s['win']} WIN x {s['loss']} LOSS). "
                          + ("ACIMA" if taxa >= 53.8 else "ABAIXO") + " do empate de 53,8%. Precisa de 300+ sinais para confiar.")
            candidatas[k] = {
                "teste": TESTE_FOREX_NOMES[k],
                "resumo": resumo,
                "taxa": taxa,
                "taxa_1_vela_depois": taxa2,
                "total": s,
                "ultimos": [u[1:] for u in ultimos[k]],
            }
        _teste_forex_cache["dados"] = {
            "ok": True,
            "mercado": "Forex (mercado aberto), M1",
            "comecou_em": datetime.fromtimestamp(TESTE_FOREX_INICIO, tz=FUSO_BR).strftime("%d/%m/%Y %H:%M"),
            "atualizado_em": datetime.now(FUSO_BR).strftime("%d/%m/%Y %H:%M"),
            "candidatas": candidatas,
            "por_par": por_par,
            "aviso": "Só conta. Não manda sinal e não mexe no grupo.",
        }
        _teste_forex_cache["quando"] = time.time()
    except Exception as erro:
        _teste_forex_cache["dados"] = {"ok": False, "erro": str(erro)[:200]}
        _teste_forex_cache["quando"] = time.time() - 240   # tenta de novo em ~1 min
    finally:
        _teste_forex_cache["rodando"] = False


@app.get("/teste-forex")
def teste_forex():

    velho = time.time() - _teste_forex_cache["quando"] >= 300
    if velho and not _teste_forex_cache["rodando"]:
        _teste_forex_cache["rodando"] = True
        threading.Thread(target=_calcular_teste_forex, daemon=True).start()

    if _teste_forex_cache["dados"]:
        dados = dict(_teste_forex_cache["dados"])
        dados["atualizando_agora"] = _teste_forex_cache["rodando"]
        return jsonify(dados)
    return jsonify({"ok": True, "calculando": True,
                    "resumo": "Calculando o teste do Forex. Abra de novo em 1 ou 2 minutos."})


# ============================================================
# TESTE SILENCIOSO — CONTRA O PREÇO ESTICADO (não manda nada)
# ============================================================
#
# Teste de 29/12/2026 com 14 pares do Forex, M1, 280 mil velas. O robô
# entra A FAVOR do movimento e acertou 49% na primeira entrada. Estas
# regras entram CONTRA o preço que já andou demais. Foram melhores no
# passado, mas testei quase 1.900 jeitos e alguns passam por sorte.
# Por isso: 2 semanas contando AO VIVO antes de virar sinal.
#
#   rsi       : RSI(14) acima de 75 -> PUT; abaixo de 25 -> CALL.
#   rsi_manha : a mesma regra, das 6h às 12h, com as médias 21 e 50
#               separadas (mais de 1,5 vela média).
#   cinco     : 5 velas da mesma cor, a última com pavio de mais de 40%
#               no lado de trás do movimento, longe da média 21 -> CONTRA.
#
# A entrada é a mesma do grupo: 1 vela de aviso, depois a entrada, o G1
# e o G2. Empate do payout 86% na primeira entrada = 53,8%.
#
# Só CONTA, com as velas reais da corretora, e só quando alguém abre a
# página. Não grava, não manda no Telegram, não muda nenhum sinal.
# Reiniciar o robô não perde nada: a conta é refeita desde o começo.
# Uso: /teste-silencioso   (ou /teste-silencioso?json=1)
# ============================================================

SILENCIOSO_INICIO = 1798599600   # 30/12/2026 00:00 (Brasília)
SILENCIOSO_FIM = SILENCIOSO_INICIO + 14 * 86400   # até 12/01/2027, 23:59
SILENCIOSO_META = 53.8
SILENCIOSO_MINIMO = 300
SILENCIOSO_PARES = [
    "EURUSD", "GBPUSD", "USDCAD", "USDCHF", "EURCHF", "CADJPY", "NZDUSD",
    "USDJPY", "EURJPY", "AUDUSD", "AUDJPY", "EURCAD", "EURAUD", "GBPAUD",
]
SILENCIOSO_NOMES = {
    "rsi": "Preço muito esticado (RSI): entra contra",
    "rsi_manha": "Preço esticado de manhã (6h às 12h): entra contra",
    "cinco": "5 velas iguais com pavio: entra contra",
}
_silencioso_cache = {"quando": 0, "dados": None, "rodando": False}
_lock_silencioso = threading.Lock()


def _silencioso_vazio():
    return {"sinais": 0, "win": 0, "loss": 0, "empate": 0, "win_g2": 0, "loss_g2": 0}


def _avaliar_silencioso(velas, inicio, fim):
    n = len(velas)
    conta = {k: _silencioso_vazio() for k in SILENCIOSO_NOMES}
    if n < 110:
        return conta

    t = [int(v[0]) for v in velas]
    o = [v[1] for v in velas]; c = [v[2] for v in velas]
    lo = [v[3] for v in velas]; hi = [v[4] for v in velas]
    cor = [(1 if c[i] > o[i] else -1 if c[i] < o[i] else 0) for i in range(n)]

    # RSI corrido, só para achar rápido os candidatos (leve para o robô).
    # O valor que decide é o calcular_rsi do robô, com 99 velas.
    aprox = [50.0] * n
    ganho = perda = 0.0
    for i in range(1, n):
        dif = c[i] - c[i - 1]
        ganho = (ganho * 13 + (dif if dif > 0 else 0)) / 14
        perda = (perda * 13 + (-dif if dif < 0 else 0)) / 14
        soma = ganho + perda
        aprox[i] = 100 * ganho / soma if soma > 0 else 50.0

    for i in range(100, n - 5):

        if not (inicio <= t[i + 2] < fim) or t[i + 4] - t[i - 98] > 104 * 60:
            continue

        esticado = aprox[i] > 72 or aprox[i] < 28
        s = cor[i]
        cinco = s != 0 and cor[i - 1] == cor[i - 2] == cor[i - 3] == cor[i - 4] == s

        if not esticado and not cinco:
            continue

        faixa = sum(hi[k] - lo[k] for k in range(i - 13, i + 1)) / 14.0
        if faixa <= 0:
            continue

        fech = c[i - 98:i + 1]
        ema21 = calcular_ema(fech, 21)
        apostas = {}

        if esticado:
            rsi = calcular_rsi(fech, 14)
            aposta = -1 if rsi > 75 else 1 if rsi < 25 else 0
            if aposta:
                apostas["rsi"] = aposta
                hora = datetime.fromtimestamp(t[i], tz=FUSO_BR).hour
                if 6 <= hora < 12 and abs(ema21 - calcular_ema(fech, 50)) > 1.5 * faixa:
                    apostas["rsi_manha"] = aposta

        if cinco:
            pavio = (min(o[i], c[i]) - lo[i]) if s > 0 else (hi[i] - max(o[i], c[i]))
            if pavio > 0.4 * (hi[i] - lo[i]) and abs(c[i] - ema21) > 2 * faixa:
                apostas["cinco"] = -s

        for nome, aposta in apostas.items():
            k = conta[nome]
            k["sinais"] += 1
            if cor[i + 2] == 0:
                k["empate"] += 1
                continue
            k["win" if cor[i + 2] == aposta else "loss"] += 1
            ganhou = aposta in (cor[i + 2], cor[i + 3], cor[i + 4])
            k["win_g2" if ganhou else "loss_g2"] += 1

    return conta


def _calcular_silencioso():
    try:
        quantas = int((time.time() - SILENCIOSO_INICIO) / 60) + 160
        quantas = max(200, min(20000, quantas))
        iq = conectar_com_timeout()
        soma = {k: _silencioso_vazio() for k in SILENCIOSO_NOMES}
        faltou = []

        for par in SILENCIOSO_PARES:
            try:
                futuro = _executor_candles.submit(_buscar_velas_antigas, iq, par, quantas)
                r = _avaliar_silencioso(futuro.result(timeout=60), SILENCIOSO_INICIO, SILENCIOSO_FIM)
            except Exception:
                faltou.append(par)
                continue
            for k in soma:
                for x in soma[k]:
                    soma[k][x] += r[k][x]
            time.sleep(1)   # deixa o robô do grupo passar na frente

        regras = []
        for k, s in soma.items():
            dec = s["win"] + s["loss"]
            decg = s["win_g2"] + s["loss_g2"]
            taxa = round(100 * s["win"] / dec, 1) if dec else None
            if dec < SILENCIOSO_MINIMO:
                situacao = "Contando... ainda tem poucos sinais"
            elif taxa > SILENCIOSO_META:
                situacao = "Acima da meta até agora"
            else:
                situacao = "Abaixo da meta até agora"
            regras.append(dict(
                s, regra=k, nome=SILENCIOSO_NOMES[k], taxa=taxa,
                taxa_g2=round(100 * s["win_g2"] / decg, 1) if decg else None,
                situacao=situacao,
            ))

        _silencioso_cache["dados"] = {
            "ok": True,
            "regras": regras,
            "pares_sem_velas": faltou,
            "terminou": time.time() >= SILENCIOSO_FIM,
            "atualizado_em": datetime.now(FUSO_BR).strftime("%d/%m/%Y %H:%M"),
            "aviso": "Só conta. Não manda sinal e não mexe no grupo.",
        }
        _silencioso_cache["quando"] = time.time()
    except Exception as erro:
        _silencioso_cache["dados"] = {"ok": False, "erro": str(erro)[:200]}
        _silencioso_cache["quando"] = time.time() - 1740   # tenta de novo em 1 min
    finally:
        _silencioso_cache["rodando"] = False


def _pagina_silencioso(dados, rodando):
    def numero(v):
        return "–" if v is None else str(v).replace(".", ",") + "%"

    corpo = ""
    if time.time() < SILENCIOSO_INICIO:
        corpo = "<p>O teste começa em 30/12/2026, às 00:00.</p>"
    elif not dados:
        corpo = "<p>Fazendo a conta. Espere 1 ou 2 minutos; a página atualiza sozinha.</p>"
    elif not dados.get("ok"):
        corpo = "<p>Não consegui pegar as velas agora. Abra de novo em 1 minuto.</p>"
    else:
        for r in dados["regras"]:
            corpo += (
                "<section><h2>" + r["nome"] + "</h2><b class=t>" + numero(r["taxa"]) + "</b>"
                "<p>na primeira entrada (meta: mais de 53,8%)</p>"
                "<p>" + str(r["win"]) + " WIN · " + str(r["loss"]) + " LOSS · "
                + str(r["empate"]) + " empates</p>"
                "<p>Até o G2: " + numero(r["taxa_g2"]) + "</p><p><b>" + r["situacao"] + "</b></p></section>"
            )
        corpo += "<p>Conta feita em " + dados["atualizado_em"] + ".</p>"
        if dados["pares_sem_velas"]:
            corpo += "<p>Pares sem velas agora: " + ", ".join(dados["pares_sem_velas"]) + ".</p>"

    return (
        "<!doctype html><html lang=pt-BR><head><meta charset=utf-8>"
        "<meta name=viewport content='width=device-width,initial-scale=1'>"
        + ("<meta http-equiv=refresh content=20>" if rodando else "")
        + "<meta name=robots content=noindex><title>Teste silencioso</title><style>"
        "body{margin:0;background:#07142e;color:#fff;font:17px/1.45 Arial,sans-serif}"
        "main{max-width:720px;margin:auto;padding:24px 16px}h1{font-size:26px;margin:0 0 6px}"
        "section{background:#0A4DFF;border-radius:16px;padding:16px 18px;margin:14px 0}"
        "h2{font-size:18px;margin:0}p{margin:5px 0}.t{font-size:40px}</style></head><body><main>"
        "<h1>Teste silencioso do Forex</h1>"
        "<p>De 30/12/2026 a 12/01/2027. Nada daqui vai para o grupo.</p>"
        + corpo + "</main></body></html>"
    )


@app.get("/teste-silencioso")
def teste_silencioso():

    with _lock_silencioso:
        velho = time.time() - _silencioso_cache["quando"] >= 1800
        if velho and not _silencioso_cache["rodando"] and time.time() >= SILENCIOSO_INICIO:
            _silencioso_cache["rodando"] = True
            threading.Thread(target=_calcular_silencioso, daemon=True).start()

    dados, rodando = _silencioso_cache["dados"], _silencioso_cache["rodando"]

    if request.args.get("json") == "1":
        return jsonify(dict(dados or {"ok": True, "regras": []}, atualizando_agora=rodando))
    return Response(_pagina_silencioso(dados, rodando), mimetype="text/html")


# ============================================================
# CONFERIR RESULTADO DE UM SINAL
# ============================================================
#
# Recebe o par e o timestamp de ABERTURA do candle de entrada.
# Procura esse candle no histórico e compara abertura x
# fechamento para dizer se um CALL ou um PUT teria acertado.
#
# Isso confere o SINAL, não a operação real da pessoa. Serve
# para medir a estratégia sem depender de anotação manual.
#
# Uso: /resultado/EURUSD?inicio=1755792060&sinal=PUT
# ============================================================

@app.get("/resultado/<par>")
def resultado_sinal(par):

    par = par.strip().upper()

    if not _par_conhecido(par):
        return jsonify({
            "par": par,
            "status": "PAR_DESCONHECIDO",
            "mensagem": "par fora das listas do robo",
        }), 400

    try:
        inicio_candle = int(
            request.args.get("inicio", 0)
        )
    except (TypeError, ValueError):
        inicio_candle = 0

    sinal = (
        request.args.get("sinal", "")
        .strip()
        .upper()
    )

    if inicio_candle <= 0 or sinal not in ("CALL", "PUT"):

        return jsonify({
            "erro": "parametros invalidos",
            "esperado": "?inicio=UNIX&sinal=CALL|PUT",
        }), 400

    # Espera o candle de entrada fechar. As durações maiores
    # (M2 e M3) voltam como null até que fechem também.
    if time.time() < inicio_candle + TIMEFRAME + FOLGA_FECHAMENTO:

        return jsonify({
            "par": par,
            "status": "AGUARDANDO",
            "mensagem": "candle ainda nao fechou",
        })

    # RESULTADO RÁPIDO: a vela já está na memória (o robô acabou
    # de buscar para analisar os pares)? Responde na hora.
    candles = None
    if TIMEFRAME == 60:
        try:
            candles = velas_da_memoria(par, inicio_candle, 3)
        except Exception:
            candles = None

    if candles is None:
        try:

            iq = conectar_com_timeout()

            # ----------------------------------------------------
            # REMENDO 3 — SÓ AS VELAS NECESSÁRIAS
            # ----------------------------------------------------
            # Antes pedia sempre 100 velas (CANDLE_COUNT). Uma
            # entrada de 3 minutos atrás precisa de umas 10 — as
            # outras 90 eram tempo e banda jogados fora, disputando
            # a MESMA conexão que os cards que o aluno está olhando
            # na tela. Era uma das causas do painel travar em
            # "BUSCANDO DADOS".
            #
            # Pendentes velhos (o worker às vezes pega um de meia
            # hora atrás) continuam recebendo o suficiente para
            # alcançar a vela, até o teto de 100.
            #
            # A folga de 8 cobre o G1 e o G2, que ficam depois da
            # vela de entrada.
            idade_velas = int(
                (time.time() - inicio_candle) / TIMEFRAME
            )

            velas_necessarias = max(
                20,
                min(CANDLE_COUNT, idade_velas + 8)
            )

            # Timeout curto: esta rota é chamada em segundo plano
            # e não pode competir com a busca dos cards, que é o
            # que o usuário está esperando na tela.
            candles = buscar_candles_com_timeout(
                iq,
                par,
                velas_necessarias,
                timeout_segundos=8
            )

        except Exception as erro:

            invalidar_conexao()

            # Devolve 200, não 502.
            #
            # O 502 fazia o PHP responder "Falha ao consultar o
            # servidor", sem status nenhum, e o painel repetia a
            # mesma consulta indefinidamente. Com 200 + status
            # INDISPONIVEL o front entende que houve falha
            # temporária e passa para o próximo pendente.
            return jsonify({
                "par": par,
                "status": "INDISPONIVEL",
                "mensagem": str(erro)[:120],
            }), 200

    por_inicio = {
        c.get("from"): c
        for c in candles
    }

    alvo = por_inicio.get(inicio_candle)

    if alvo is None:

        return jsonify({
            "par": par,
            "status": "NAO_ENCONTRADO",
            "mensagem": "candle fora do historico disponivel",
        })

    # A ABERTURA é sempre a do candle de entrada. O que muda
    # entre M1, M2 e M3 é qual FECHAMENTO usamos:
    #
    #   M1 -> fecha no próprio candle de entrada
    #   M2 -> fecha um candle depois
    #   M3 -> fecha dois candles depois
    #
    # Assim medimos as três durações da MESMA entrada, sem
    # precisar de sinais diferentes.

    abertura = alvo["open"]

    def avaliar(velas):

        ultimo = por_inicio.get(
            inicio_candle + (velas - 1) * TIMEFRAME
        )

        if ultimo is None:
            return None

        # Ainda não fechou (com folga).
        if time.time() < ultimo["from"] + TIMEFRAME + FOLGA_FECHAMENTO:
            return None

        fechamento = ultimo["close"]

        if fechamento > abertura:
            direcao = "ALTA"
        elif fechamento < abertura:
            direcao = "BAIXA"
        else:
            direcao = "DOJI"

        if direcao == "DOJI":
            return "EMPATE"

        if sinal == "CALL" and direcao == "ALTA":
            return "WIN"

        if sinal == "PUT" and direcao == "BAIXA":
            return "WIN"

        return "LOSS"

    m1 = avaliar(1)
    m2 = avaliar(2)
    m3 = avaliar(3)

    # ----------------------------------------------------
    # ETAPAS DO GALE — DIFERENTE DE M2 E M3
    # ----------------------------------------------------
    # m2 e m3 medem a MESMA entrada com expiração maior:
    # comparam a abertura da vela de entrada com o fechamento
    # de 2 ou 3 velas depois.
    #
    # Gale é outra coisa: é uma ENTRADA NOVA na vela seguinte.
    # Vale a abertura DELA contra o fechamento DELA.
    #
    # Usar m2 no lugar do G1 daria resultado errado no grupo.

    def avaliar_gale(velas_depois):

        vela = por_inicio.get(
            inicio_candle + (velas_depois * TIMEFRAME)
        )

        if vela is None:
            return None

        # Ainda não fechou (com folga).
        if time.time() < vela["from"] + TIMEFRAME + FOLGA_FECHAMENTO:
            return None

        if vela["close"] > vela["open"]:
            direcao_vela = "ALTA"
        elif vela["close"] < vela["open"]:
            direcao_vela = "BAIXA"
        else:
            return "EMPATE"

        if sinal == "CALL" and direcao_vela == "ALTA":
            return "WIN"

        if sinal == "PUT" and direcao_vela == "BAIXA":
            return "WIN"

        return "LOSS"

    g1 = avaliar_gale(1)
    g2 = avaliar_gale(2)

    # Grava o resultado no histórico.
    #
    # O UPDATE só atinge a linha daquele par + entrada + sinal,
    # e só se ela ainda estiver sem resultado. Por isso:
    #   - consultar várias vezes não duplica;
    #   - um resultado antigo nunca é alterado;
    #   - o resultado não cai no sinal errado.
    gravado = False
    resultado_final = None
    etapa_final = 0
    sem_confirmacao = False

    # EMPATE NA ENTRADA
    #
    # Antes, se a vela de entrada fechava no mesmo preço, nada
    # acontecia: nem WIN, nem LOSS, nem EMPATE. O grupo ficava
    # com a entrada sem resultado nenhum, e a trava segurava o
    # próximo sinal até soltar por tempo.
    if m1 in ("WIN", "LOSS", "EMPATE"):

        # ----------------------------------------------------
        # LOSS SÓ DEPOIS DE PERDER AS TRÊS
        # ----------------------------------------------------
        #   entrada ganha            -> WIN
        #   perde e G1 ganha         -> WIN 1G
        #   perde, perde, G2 ganha   -> WIN 2G
        #   perde as três            -> LOSS
        #
        # ATENÇÃO AO BANCO: o resultado só é gravado quando a
        # sequência FECHA. Enquanto ela corre, a linha continua
        # sem resultado — e é justamente isso que faz o worker
        # voltar nela no próximo ciclo. Se gravasse antes, a
        # linha sairia da fila e o WIN 1G nunca chegaria ao
        # grupo.

        resultado_final = None
        etapa_final = 0

        if m1 == "WIN":
            resultado_final = "WIN"
            etapa_final = 0

        elif m1 == "EMPATE":
            # Vela de entrada sem movimento: o valor volta para o
            # aluno, a operação acaba aqui, sem gale.
            resultado_final = "EMPATE"
            etapa_final = 0

        elif g1 == "WIN":
            resultado_final = "WIN"
            etapa_final = 1

        elif g1 == "EMPATE":
            resultado_final = "EMPATE"
            etapa_final = 1

        elif g1 == "LOSS":

            if g2 == "WIN":
                resultado_final = "WIN"
                etapa_final = 2

            elif g2 == "EMPATE":
                resultado_final = "EMPATE"
                etapa_final = 2

            elif g2 == "LOSS":
                resultado_final = "LOSS"
                etapa_final = 2

        # Válvula de segurança: se depois de 15 minutos a
        # sequência ainda não fechou (mercado fechou, vela não
        # veio), encerra com o que se sabe. Sem isto a linha
        # ficaria para sempre na fila do worker.
        #
        # NÃO CHUTA MAIS O RESULTADO. Antes, sem a vela do gale,
        # mandava "LOSS" (ou "WIN") no escuro — e às vezes o G1
        # tinha ganhado. Agora fecha a sequência SEM inventar: o
        # grupo recebe "resultado sem confirmação" e o anti-loss
        # não conta isso como LOSS.
        if (
            resultado_final is None
            and time.time() - inicio_candle > 900
        ):
            sem_confirmacao = True
            try:
                gravado_sc = registrar_resultado_historico(par, inicio_candle, sinal, m1)
            except Exception:
                gravado_sc = False
            if gravado_sc:
                print("RESULTADO:", par, inicio_candle, "sem vela do gale — fechado sem confirmação")
                if foi_avisado_telegram(par, inicio_candle, sinal):
                    try:
                        hora_sc =datetime.fromtimestamp(int(inicio_candle), tz=FUSO_BR).strftime("%H:%M")
                        enviar_telegram_foto(
                            None,
                            f"⚠️ <b>RESULTADO SEM CONFIRMAÇÃO</b> · {nome_bonito(par)}\n"
                            "────────────\n"
                            f"🔁 Entrada das {hora_sc}\n"
                            "A corretora não entregou a vela do gale.\n"
                            "Confira no gráfico da sua corretora.",
                        )
                    except Exception:
                        pass
                try:
                    encerrar_sequencia(par, inicio_candle)
                except Exception:
                    pass

        if resultado_final:

            # Grava a vela da ENTRADA no histórico — é ela que
            # mede a estratégia. Um "WIN 2G" foi, na origem,
            # uma leitura errada; contar como acerto ensinaria
            # o sistema a repetir o erro.
            try:
                gravado = registrar_resultado_historico(
                    par,
                    inicio_candle,
                    sinal,
                    m1,
                )
            except Exception:
                gravado = False

            # Só manda o Telegram na primeira gravação. A rota
            # é consultada várias vezes pro mesmo sinal.
            if gravado:

                # Guarda também o resultado que o GRUPO vai ver, com o
                # gale já considerado. É ele que alimenta o relatório de
                # sessão — sem isto, um "WIN 1G" apareceria lá como ❌.
                try:
                    registrar_final_historico(
                        par,
                        inicio_candle,
                        sinal,
                        resultado_final,
                        etapa_final,
                    )
                except Exception:
                    pass

                # SO MANDA O RESULTADO SE A ENTRADA FOI AO GRUPO.
                #
                # Antes o resultado saia sempre. Como a trava deixa
                # uma operacao por vez, varios sinais ficavam so
                # gravados no banco sem serem anunciados -- e o grupo
                # recebia WIN/LOSS de entradas que nunca viu.
                if foi_avisado_telegram(par, inicio_candle, sinal):
                    try:
                        imagem, caption = montar_resultado_gale(
                            par,
                            sinal,
                            inicio_candle,
                            resultado_final,
                            etapa_final,
                        )
                        # Cartao completo (sticker + texto) em cada sinal,
                        # como sempre foi. A imagem da hora vem A MAIS.
                        enviar_telegram_foto(imagem, caption)

                        # 3º LOSS do dia (6º, 9º...): aviso da pausa (5, 10 ou 20 min).
                        if resultado_final == "LOSS":
                            try:
                                anti_loss_avisar_pausa()
                            except Exception:
                                pass

                        # O mesmo resultado no grupo grátis, se
                        # este sinal fez parte de uma lista.
                        try:
                            gratis_ao_enviar_resultado(
                                par, inicio_candle, sinal,
                                resultado_final, etapa_final,
                                imagem, caption,
                            )
                        except Exception as erro:
                            print("GRATIS: resultado não copiado —", str(erro)[:120])
                    except Exception:
                        pass

                try:
                    encerrar_sequencia(par, inicio_candle)
                except Exception:
                    pass

    # Devolve também os preços usados na conferência, para que
    # o resultado possa ser auditado contra o gráfico da
    # corretora. Sem isso não há como saber se uma divergência
    # veio do cálculo ou do momento da entrada.
    return jsonify({
        "par": par,
        "sinal": sinal,
        "status": m1 or "AGUARDANDO",
        "m1": m1,
        "m2": m2,
        "m3": m3,
        "abertura": abertura,
        "fechamento": alvo["close"],
        "maxima": alvo["high"],
        "minima": alvo["low"],
        "candle_de": alvo["from"],
        "candle_ate": alvo["to"],
        "inicio": inicio_candle,
        "historico_gravado": gravado,
        # Etapas do gale: o acompanhante usa para saber se a vela
        # daquela etapa foi conferida DE VERDADE.
        "g1": g1,
        "g2": g2,
        "final": resultado_final,
        "etapa": etapa_final,
        "sem_confirmacao": sem_confirmacao,
    })


# ============================================================
# RESULTADO EM M5 / M15 (Lista de Sinais) — 14/12/2026
# ============================================================
#
# Mesma conta da rota /resultado (entrada, G1, G2), mas com velas
# de 5 ou 15 minutos. É só conferência:
#   - NÃO grava no histórico (o aprendizado é do M1);
#   - NÃO manda nada para o Telegram;
#   - NÃO entra no anti-loss.
# O painel chama: /resultado-tf/<par>?inicio=UNIX&sinal=CALL|PUT&tf=5|15
# ============================================================

@app.get("/resultado-tf/<par>")
def resultado_sinal_tf(par):

    par = par.strip().upper()

    try:
        minutos = int(request.args.get("tf", "5"))
    except (TypeError, ValueError):
        minutos = 0

    if minutos not in (5, 15):
        return jsonify({"erro": "tf deve ser 5 ou 15"}), 400

    tf = TFS_PERMITIDOS[minutos]

    try:
        inicio_candle = int(request.args.get("inicio", 0))
    except (TypeError, ValueError):
        inicio_candle = 0

    sinal = request.args.get("sinal", "").strip().upper()

    if inicio_candle <= 0 or sinal not in ("CALL", "PUT") or inicio_candle % tf != 0:
        return jsonify({
            "erro": "parametros invalidos",
            "esperado": "?inicio=UNIX (abertura da vela M" + str(minutos) + ")&sinal=CALL|PUT&tf=" + str(minutos),
        }), 400

    if par not in (PARES + PARES_FOREX + PARES_ACOES):
        return jsonify({"erro": "par desconhecido", "par": par}), 400

    # Espera a vela de entrada fechar.
    if time.time() < inicio_candle + tf + FOLGA_FECHAMENTO:
        return jsonify({
            "par": par,
            "status": "AGUARDANDO",
            "mensagem": "vela ainda nao fechou",
            "timeframe": "M" + str(minutos),
        })

    try:
        iq = conectar_com_timeout()
        idade_velas = int((time.time() - inicio_candle) / tf)
        velas_necessarias = max(10, min(CANDLE_COUNT, idade_velas + 5))
        candles = buscar_candles_com_timeout(
            iq,
            par,
            velas_necessarias,
            timeout_segundos=8,
            tf=tf,
        )
    except Exception as erro:
        invalidar_conexao()
        # 200 com INDISPONIVEL, igual à rota do M1: o painel passa
        # para o próximo pendente e tenta de novo depois.
        return jsonify({
            "par": par,
            "status": "INDISPONIVEL",
            "mensagem": str(erro)[:120],
            "timeframe": "M" + str(minutos),
        }), 200

    por_inicio = {c.get("from"): c for c in (candles or [])}

    alvo = por_inicio.get(inicio_candle)

    if alvo is None:
        return jsonify({
            "par": par,
            "status": "NAO_ENCONTRADO",
            "mensagem": "vela fora do historico disponivel",
            "timeframe": "M" + str(minutos),
        })

    abertura = alvo["open"]

    def fechou(vela):
        return time.time() >= vela["from"] + tf + FOLGA_FECHAMENTO

    def comparar(abre, fecha):
        if fecha > abre:
            direcao = "ALTA"
        elif fecha < abre:
            direcao = "BAIXA"
        else:
            return "EMPATE"
        if (sinal == "CALL" and direcao == "ALTA") or (sinal == "PUT" and direcao == "BAIXA"):
            return "WIN"
        return "LOSS"

    # m1/m2/m3: a MESMA entrada fechando 1, 2 ou 3 velas depois.
    def avaliar(velas):
        ultimo = por_inicio.get(inicio_candle + (velas - 1) * tf)
        if ultimo is None or not fechou(ultimo):
            return None
        return comparar(abertura, ultimo["close"])

    # G1/G2: entrada NOVA na vela seguinte (abertura dela contra o fechamento dela).
    def avaliar_gale(velas_depois):
        vela = por_inicio.get(inicio_candle + velas_depois * tf)
        if vela is None or not fechou(vela):
            return None
        return comparar(vela["open"], vela["close"])

    m1 = avaliar(1)
    m2 = avaliar(2)
    m3 = avaliar(3)
    g1 = avaliar_gale(1)
    g2 = avaliar_gale(2)

    resultado_final = None
    etapa_final = 0
    sem_confirmacao = False

    if m1 == "WIN":
        resultado_final, etapa_final = "WIN", 0
    elif m1 == "EMPATE":
        resultado_final, etapa_final = "EMPATE", 0
    elif m1 == "LOSS":
        if g1 == "WIN":
            resultado_final, etapa_final = "WIN", 1
        elif g1 == "EMPATE":
            resultado_final, etapa_final = "EMPATE", 1
        elif g1 == "LOSS":
            if g2 == "WIN":
                resultado_final, etapa_final = "WIN", 2
            elif g2 == "EMPATE":
                resultado_final, etapa_final = "EMPATE", 2
            elif g2 == "LOSS":
                resultado_final, etapa_final = "LOSS", 2

    # Válvula de segurança (igual ao M1, na escala do tempo escolhido):
    # passou o tempo das 3 velas + 15 min e a vela do gale não veio ->
    # fecha SEM inventar resultado.
    if (
        m1 in ("WIN", "LOSS", "EMPATE")
        and resultado_final is None
        and time.time() - inicio_candle > 3 * tf + 900
    ):
        sem_confirmacao = True

    return jsonify({
        "par": par,
        "sinal": sinal,
        "timeframe": "M" + str(minutos),
        "status": m1 or "AGUARDANDO",
        "m1": m1,
        "m2": m2,
        "m3": m3,
        "abertura": abertura,
        "fechamento": alvo["close"],
        "maxima": alvo["high"],
        "minima": alvo["low"],
        "candle_de": alvo["from"],
        "candle_ate": alvo["to"],
        "inicio": inicio_candle,
        "historico_gravado": False,
        "g1": g1,
        "g2": g2,
        "final": resultado_final,
        "etapa": etapa_final,
        "sem_confirmacao": sem_confirmacao,
    })


# ============================================================
# UM PAR
# ============================================================

@app.get("/candles/<par>")
def candles_par(par):

    inicio = time.time()

    par = par.strip().upper()

    if not _par_conhecido(par):
        return jsonify({
            "ok": False,
            "par": par,
            "erro": "par desconhecido",
        }), 400

    try:

        iq = conectar_com_timeout()

        candles = buscar_candles_com_timeout(
            iq,
            par,
            CANDLE_COUNT
        )

        if not candles:

            raise RuntimeError(
                "A IQ Option não retornou candles."
            )

        analise = analisar_sinal(
            candles,
            par=par
        )

        # Mesma antecedência da rota de vários pares, para as
        # duas nunca discordarem sobre qual é a vela de
        # entrada. Ver o comentário longo lá.
        analise_tg = adiantar_entrada(analise)

        try:
            # Adianta ANTES de gravar: é este horário que vai
            # para o banco, e é dele que o worker tira a vela
            # para conferir o resultado.
            # Só registra. O grupo do Telegram é assunto do worker
            # (ver _chamada_do_worker): esta rota é chamada pelas
            # páginas do site e não pode mandar sinal.
            registrar_sinal(par, analise_tg)
        except Exception:
            pass

        tempo = round(
            time.time() - inicio,
            2
        )

        return jsonify({

            "ok": True,

            "fonte":
                "IQ Option",

            "servico":
                "Academy Trading",

            "somente_dados":
                True,

            "operacao":
                False,

            "par":
                par,

            "timeframe":
                "M1",

            "quantidade":
                len(candles),

            "tempo_resposta":
                tempo,

            "timestamp":
                int(time.time()),

            "sinal":
                analise.get("sinal"),

            "status":
                analise.get("status"),

            "confianca":
                analise.get("confianca"),

            "hora":
                analise.get("hora"),

            "expira_em":
                analise_tg.get("entrada_em"),

            "entrada":
                analise_tg.get("entrada"),

            "entrada_em":
                analise_tg.get("entrada_em"),

            "preco":
                analise.get("preco"),

            "rsi":
                analise.get("rsi"),

            "mm":
                analise.get("mm"),

            "pivo":
                analise.get("pivo"),

            "ema21":
                analise.get("ema21"),

            "ema50":
                analise.get("ema50"),

            "tendencia":
                analise.get("tendencia"),

            "rompimento":
                analise.get("rompimento"),

            "pullback":
                analise.get("pullback"),

            "mhi":
                analise.get("mhi"),

            "fibo":
                analise.get("fibo"),

            "fibo_nivel":
                analise.get("fibo_nivel"),

            "pontos_call":
                analise.get("pontos_call"),

            "pontos_put":
                analise.get("pontos_put"),

            "ajuste_historico_call":
                analise.get("ajuste_historico_call", 0),

            "ajuste_historico_put":
                analise.get("ajuste_historico_put", 0),

            "taxa_historica":
                analise.get("taxa_historica"),

            "amostra_historica":
                analise.get("amostra_historica", 0),

            "qualidade_sinal":
                analise.get("qualidade_sinal", "AGUARDANDO"),

            "motivo_filtro":
                analise.get("motivo_filtro"),

            "validade":
                "1 minuto",

            "estrategia":
                ESTRATEGIA,

            "candles":
                candles,

            "resultados":
                [analise],

        })

    except Exception as erro:

        # Se a conexão caiu,
        # força nova conexão na próxima chamada.

        global _iq

        _iq = None

        return jsonify({

            "ok": False,

            "fonte":
                "IQ Option",

            "servico":
                "Academy Trading",

            "somente_dados":
                True,

            "operacao":
                False,

            "par":
                par,

            "erro":
                str(erro),

            "tipo_erro":
                type(erro).__name__,

            "etapa":
                "conexão/candles/análise",

        }), 503


# ============================================================
# MÚLTIPLOS PARES
# ============================================================

# ============================================================
# ANÁLISE EM M5 / M15  (rota separada, não mexe no M1)
# ============================================================
#
# Usada pela janela "DW Sinal" quando o aluno escolhe M5 ou M15.
#
#   /analise-tf?tf=5&mercado=otc            -> até 5 pares do mercado
#   /analise-tf?tf=15&pares=EURUSD-OTC      -> só esse par
#
# O QUE ELA NÃO FAZ (de propósito):
#   - não grava no banco (o histórico continua sendo só do M1);
#   - não manda nada para o grupo do Telegram;
#   - não usa o ajuste de histórico, que foi aprendido em M1.
#
# A ENTRADA é no começo do PRÓXIMO minuto, com expiração de 5 ou
# 15 minutos a partir dela. O site confere o resultado com a
# abertura do 1º minuto e o fechamento do último.
# ============================================================

TFS_PERMITIDOS = {1: 60, 5: 300, 15: 900}


@app.get("/analise-tf")
def analise_tf():

    inicio_req = time.time()

    try:
        minutos = int(request.args.get("tf", "5"))
    except (TypeError, ValueError):
        minutos = 5

    if minutos not in TFS_PERMITIDOS:
        return jsonify({"ok": False, "erro": "tf deve ser 1, 5 ou 15"}), 400

    tf = TFS_PERMITIDOS[minutos]

    # Lista de Sinais M5/M15 (alinhar=1): a entrada é na ABERTURA da
    # próxima vela do tempo escolhido (M5: 10:05, 10:10...; M15: 10:15,
    # 10:30...). Sem alinhar, continua como antes (próximo minuto).
    alinhar = request.args.get("alinhar", "") == "1"

    mercado = request.args.get("mercado", "otc").strip().lower()

    if mercado == "forex":
        lista_base = PARES_FOREX
    elif mercado == "acoes":
        lista_base = PARES_ACOES
    else:
        lista_base = PARES

    pedidos = [
        p.strip().upper()
        for p in request.args.get("pares", "").split(",")
        if p.strip()
    ]

    if pedidos:
        # Só aceita nomes que o robô conhece (nome errado trava a biblioteca).
        pares = [p for p in pedidos if p in (PARES + PARES_FOREX + PARES_ACOES)][:5]
    else:
        # Sem par escolhido: 5 pares do mercado, girando a cada 3 minutos.
        lista = list(lista_base)
        if len(lista) > 5:
            giro = int(time.time() // 180) % len(lista)
            lista = (lista[giro:] + lista[:giro])[:5]
        pares = lista

    try:
        velas_pedidas = int(request.args.get("velas", 0))
    except (TypeError, ValueError):
        velas_pedidas = 0
    velas_pedidas = max(0, min(CANDLE_COUNT, velas_pedidas))

    resultados = []

    try:
        iq = conectar_com_timeout()
    except Exception as erro:
        invalidar_conexao()
        return jsonify({"ok": False, "erro": "Sem conexão com a corretora: " + str(erro)[:120]}), 503

    for par in pares:

        # Mesmo cuidado da rota /candles: não estourar os ~30s do gunicorn.
        if time.time() - inicio_req > 20:
            resultados.append({"par": par, "sinal": "AGUARDANDO", "status": "PULADO",
                               "entrada_em": None, "entrada": "--:--"})
            continue

        try:
            dados = buscar_candles_com_timeout(
                iq, par, CANDLE_COUNT, timeout_segundos=8, tf=tf
            )

            # par=None: o ajuste de histórico foi aprendido em M1, não vale aqui.
            analise = analisar_sinal(dados, par=None, tf=tf)

            if analise.get("sinal") in ("CALL", "PUT"):
                if alinhar:
                    entrada_em = (int(time.time()) // tf + 1) * tf
                else:
                    entrada_em = (int(time.time()) // 60 + 1) * 60
                analise["entrada_em"] = entrada_em
                analise["entrada"] = datetime.fromtimestamp(
                    entrada_em, tz=FUSO_BR
                ).strftime("%H:%M")
                analise["expira_em"] = entrada_em + tf

            analise["validade"] = str(minutos) + (" minuto" if minutos == 1 else " minutos")

            item = {"par": par, "timeframe": "M" + str(minutos)}
            item.update(analise)
            if velas_pedidas:
                item["candles"] = dados[-velas_pedidas:]
            resultados.append(item)

        except Exception as erro:
            resultados.append({"par": par, "sinal": "AGUARDANDO", "status": "ERRO",
                               "erro": str(erro)[:120], "entrada_em": None, "entrada": "--:--"})

    return jsonify({
        "ok": True,
        "fonte": "IQ Option",
        "servico": "Academy Trading",
        "somente_dados": True,
        "operacao": False,
        "timeframe": "M" + str(minutos),
        "mercado": mercado,
        "resultados": resultados,
        "timestamp": int(time.time()),
    })


@app.get("/candles")
def candles():

    # REMENDO 2 (parte 1) — marca quando a requisição começou.
    # É com isto que descobrimos quanto a CONEXÃO custou, para
    # dar ao lote de pares todo o tempo que realmente sobra.
    inicio_requisicao = time.time()

    try:

        iq = conectar_com_timeout()

        pares_param = request.args.get(
            "pares",
            ""
        ).strip()

        # Qual mercado usar quando NÃO vier ?pares= explícito.
        #
        # PADRÃO (sem ?mercado= ou com "todos"): OTC + Forex
        # juntos, rotacionando entre os dois. OTC garante que
        # sempre tem sinal aparecendo (roda 24h); Forex entra
        # quando o mercado real está aberto e some sozinho
        # (via checagem de MERCADO FECHADO em analisar_sinal)
        # quando não está.
        #
        # "otc"   -> só os pares sintéticos.
        # "forex" -> só o mercado real.
        # "acoes" -> só ações.
        mercado = request.args.get(
            "mercado",
            "todos"
        ).strip().lower()

        if mercado == "forex":
            lista_base = PARES_FOREX
        elif mercado == "acoes":
            lista_base = PARES_ACOES
        elif mercado == "otc":
            lista_base = PARES
        else:
            # "todos" ou qualquer valor não reconhecido:
            # combina OTC + Forex.
            lista_base = PARES + PARES_FOREX

        # Mercado sem nenhum ativo configurado. Precisa ser
        # verificado ANTES da rotação, porque ela faz
        # "% len(lista_base)" e dividir por zero derruba a rota.
        if not lista_base and not pares_param:

            return jsonify({
                "ok": True,
                "fonte": "IQ Option",
                "servico": "Academy Trading",
                "somente_dados": True,
                "operacao": False,
                "timeframe": "M1",
                "mercado": mercado,
                "aviso": (
                    "Nenhum ativo configurado para este "
                    "mercado. Use /ativos para descobrir os "
                    "nomes corretos."
                ),
                "resultados": [],
                "timestamp": int(time.time()),
            })

        # PARES FIXOS
        #
        # Diferente de ?pares=, que substitui a rotação, o
        # ?fixos= apenas GARANTE que aqueles pares venham na
        # resposta. O restante do grupo continua girando
        # normalmente.
        #
        # Serve para o painel travar um par que está no meio de
        # uma sequência de gale: sem isso o card sumiria da
        # tela na próxima rotação e não haveria como continuar
        # a recuperação naquele mesmo ativo.
        fixos_param = request.args.get(
            "fixos",
            ""
        ).strip()

        fixos = [
            p.strip().upper()
            for p in fixos_param.split(",")
            if p.strip()
        ]

        # Só aceita pares que realmente existem na lista do
        # mercado, para o parâmetro não virar porta de entrada
        # para ativo inválido.
        fixos = [p for p in fixos if p in lista_base]

        if pares_param:

            pares = [
                p.strip().upper()
                for p in
                pares_param.split(",")
                # Nome fora das listas trava a biblioteca: ignora.
                if p.strip() and _par_conhecido(p)
            ]

        else:

            # Sem par específico: alterna automaticamente
            # qual grupo de pares mostrar, pra nunca buscar
            # mais que TAMANHO_GRUPO de uma vez só (mais rápido
            # e seguro), cobrindo todos os pares ao longo de
            # algumas atualizações.

            TAMANHO_GRUPO = 5

            # ------------------------------------------------------
            # ROTAÇÃO DOS PARES: 180 segundos (3 minutos)
            # ------------------------------------------------------
            # Era 120s. O motivo da troca é a sequência de gale:
            #
            #   entrada  ->  60s
            #   G1       ->  60s
            #   G2       ->  60s
            #                ----
            #                180s
            #
            # Com 120s o grupo trocava ANTES de a sequência fechar.
            # O par saía da tela no meio do G2 e o aluno ficava sem
            # ver onde a recuperação terminou.
            #
            # 180 também é o mesmo intervalo do worker do Telegram
            # (INTERVALO_WORKER) e da espera entre sinais no grupo.
            # Com tudo no mesmo compasso, uma volta do robô equivale
            # a uma operação inteira.
            #
            # IMPORTANTE: o front-end precisa buscar no mesmo ritmo.
            # Se o site continuar pedindo de 120 em 120s, ele faz uma
            # busca a mais por rodada e recebe o mesmo grupo duas
            # vezes — não quebra, mas é pedido à toa no servidor.
            #
            # Isto NÃO substitui o ?fixos=: um sinal que nasce no fim
            # da janela ainda pode perder o G2. O fixos é quem trava
            # o par até a sequência acabar.
            ROTACAO_SEG = 180

            indice_rotativo = int(
                time.time() // ROTACAO_SEG
            ) % len(lista_base)

            pares = [
                lista_base[(indice_rotativo + i) % len(lista_base)]
                for i in range(
                    min(TAMANHO_GRUPO, len(lista_base))
                )
            ]

        # Junta os pares fixos na frente, sem repetir.
        # Eles entram primeiro porque são os que o painel
        # precisa manter na tela (sequência de gale aberta).
        if fixos:

            pares = fixos + [
                p for p in pares if p not in fixos
            ]

        # Segurança extra: nunca busca mais que 5 pares
        # numa chamada só, mesmo se pedirem explicitamente
        # mais que isso via ?pares= ou ?fixos=.
        #
        # Como os fixos vêm na frente, eles nunca são cortados.

        pares = pares[:5]

        # Lista de pares vazia (ex.: mercado de ações ainda não
        # configurado). Devolve resposta vazia em vez de tentar
        # buscar e derrubar a conexão.
        if not pares:

            return jsonify({
                "ok": True,
                "fonte": "IQ Option",
                "servico": "Academy Trading",
                "somente_dados": True,
                "operacao": False,
                "timeframe": "M1",
                "mercado": mercado,
                "aviso": (
                    "Nenhum ativo configurado para este "
                    "mercado. Use /ativos para descobrir os "
                    "nomes corretos."
                ),
                "resultados": [],
                "timestamp": int(time.time()),
            })

        resultados = []

        # ------------------------------------------------
        # REMENDO 2 (parte 2) — ORÇAMENTO QUE SOBRA DE VERDADE
        # ------------------------------------------------
        # O gunicorn mata o worker que passa do tempo limite,
        # por volta dos 30 segundos. Por isso existe um teto.
        #
        # Antes o orçamento era FIXO em 14s, calculado supondo
        # que a conexão tinha gasto 8s. Só que a conexão é
        # persistente: quase sempre ela já está aberta e gasta
        # perto de zero. O orçamento continuava apertado sem
        # motivo, e os últimos pares do grupo voltavam com
        # status PULADO — card vazio na tela do aluno — com o
        # relógio ainda sobrando.
        #
        # Agora medimos quanto a conexão realmente custou e
        # damos o resto ao lote:
        #
        #   conexão já aberta (0s)  -> 22s para os 5 pares
        #   conexão fria    (8s)    -> 14s, igual a antes
        #
        # O pior caso continua em 22s no total, com folga de
        # 8s até o limite do gunicorn.
        # Teto do tempo TOTAL da resposta: conexão + busca dos pares.
        #
        # Era 22. Subiu para 26 porque a conexão pode agora levar até
        # 20s na primeira vez (CONEXAO_TIMEOUT). Com 22, sobrariam 2s
        # para os 5 pares — caía no mínimo de 6 e a resposta estouraria
        # os 26 mesmo assim, sem ninguém ter medido isso.
        #
        # Com 26 a conta fecha honesta:
        #   conexão fria (20s) + mínimo dos pares (6s) = 26s
        #   conexão já aberta (~0s) + pares (26s)      = 26s
        #
        # O gunicorn mata por volta dos 30, então sobram 4s de folga
        # nos dois casos.
        TETO_RESPOSTA = 26

        gasto_conexao = time.time() - inicio_requisicao

        ORCAMENTO_TOTAL = max(
            6,
            TETO_RESPOSTA - gasto_conexao
        )

        TIMEOUT_POR_PAR = 5

        # ------------------------------------------------
        # VELAS SOB ENCOMENDA (?velas=N)
        # ------------------------------------------------
        # O painel de cards não usa as velas — por isso elas
        # saíram da resposta, e o JSON ficou ~98% menor.
        #
        # Mas a página do gráfico (Sinal IA) DESENHA os candles:
        # sem eles o quadro fica em "AGUARDANDO CANDLES REAIS"
        # para sempre. Ela agora pede o que precisa com ?velas=N.
        #
        # Quem não pede continua recebendo a resposta leve. É
        # esse o ponto: o peso só existe para quem usa.
        #
        # O teto de 100 é o mesmo CANDLE_COUNT da busca — pedir
        # mais que isso não traria nada e só serviria para alguém
        # de fora inflar a resposta.
        try:
            velas_pedidas = int(request.args.get("velas", 0))
        except (TypeError, ValueError):
            velas_pedidas = 0

        velas_pedidas = max(0, min(CANDLE_COUNT, velas_pedidas))

        inicio_lote = time.time()

        for par in pares:

            gasto = time.time() - inicio_lote
            restante = ORCAMENTO_TOTAL - gasto

            if restante < 3:

                resultados.append({
                    "par": par,
                    "timeframe": "M1",
                    "quantidade": 0,
                    "sinal": "AGUARDANDO",
                    "status": "PULADO",
                    # REMENDO 4 — campos de horário sempre
                    # presentes. Sem eles o painel criava um
                    # pendente com horário nulo, que ficava
                    # entalado na lista.
                    "entrada_em": None,
                    "expira_em": None,
                    "entrada": "--:--",
                    "hora": "--:--",
                    "erro": (
                        "Tempo da requisicao esgotado. "
                        "Este par entra na proxima atualizacao."
                    ),
                })

                continue

            try:

                dados = buscar_candles_com_timeout(
                    iq,
                    par,
                    CANDLE_COUNT,
                    timeout_segundos=min(
                        TIMEOUT_POR_PAR,
                        int(restante)
                    )
                )

                analise = analisar_sinal(
                    dados,
                    par=par
                )

                # ------------------------------------------
                # MESMA ENTRADA PARA O SITE E PARA O GRUPO
                # ------------------------------------------
                # Antes o adiantamento valia SÓ para o
                # Telegram. O painel recebia a entrada crua,
                # que abre no mesmo instante em que a vela
                # analisada fecha.
                #
                # Na prática o card nascia mandando entrar num
                # minuto que JÁ estava correndo, e o aluno via
                # "⚠️ tarde — 13s" em vez de "ENTRAR AGORA".
                # Não dava tempo de abrir a corretora e clicar.
                #
                # Havia um segundo problema, mais silencioso:
                # o painel conferia o resultado numa vela e o
                # banco gravava OUTRA, porque o Telegram usava
                # a versão adiantada. Duas contagens para o
                # mesmo sinal.
                #
                # Agora os dois usam a mesma vela de entrada.
                #
                # TROCA CONSCIENTE (a mesma do Telegram): a
                # análise lê a vela que acabou de fechar, então
                # empurrar a entrada deixa essa leitura um
                # minuto mais velha. Sem tempo de aviso, porém,
                # o sinal não serve para nada.
                #
                # Controlado por VELAS_ANTECEDENCIA no Render.
                analise_tg = adiantar_entrada(analise)

                # Guarda o contexto do sinal para o histórico.
                # Falhar aqui não pode derrubar a resposta.
                # Só notifica o Telegram quando é linha NOVA,
                # pra rotação repetida do mesmo par/candle não
                # mandar o mesmo sinal de novo.
                try:
                    registrar_sinal(par, analise_tg)

                    # Só o worker manda para o grupo. A página do
                    # aluno só registra o sinal no banco.
                    #
                    # "Ainda não avisado" no lugar de "linha nova":
                    # se um aluno registrou o sinal primeiro, o
                    # worker ainda pode anunciá-lo.
                    if (
                        _chamada_do_worker()
                        and _worker_da_geracao_atual()
                        and _aquecido()
                        and analise_tg.get("sinal") in ("CALL", "PUT")
                        and _entrada_da_tempo(analise_tg.get("entrada_em"))
                        and not foi_avisado_telegram(
                            par,
                            analise_tg.get("entrada_em"),
                            analise_tg.get("sinal"),
                        )
                        and pode_enviar_sinal_agora(
                            par,
                            analise_tg.get("entrada_em"),
                            analise_tg.get("sinal"),
                        )
                        and reservar_aviso_telegram(
                            par,
                            analise_tg.get("entrada_em"),
                            analise_tg.get("sinal"),
                        )
                    ):
                        # Linha CT/CS/RV do cartão (só informação).
                        # Vale também para a cópia do grupo grátis.
                        try:
                            analise_tg["leitura_grafico"] = texto_leitura_grafico(
                                descartar_vela_aberta(dados, TIMEFRAME)
                            )
                        except Exception:
                            pass

                        enviar_telegram_foto(
                            escolher_imagem_sinal(analise_tg.get("sinal")),
                            montar_caption_sinal(par, analise_tg),
                        )
                        marcar_avisado_telegram(
                            par,
                            analise_tg.get("entrada_em"),
                            analise_tg.get("sinal"),
                        )

                        # Cópia para o grupo grátis, se estiver
                        # num horário de lista e ela não tiver 5.
                        try:
                            gratis_ao_enviar_sinal(par, analise_tg)
                        except Exception as erro:
                            print("GRATIS: sinal não copiado —", str(erro)[:120])
                except Exception:
                    pass

                resultados.append({

                    "par":
                        par,

                    "timeframe":
                        "M1",

                    # ------------------------------------
                    # REMENDO 1 — AS 100 VELAS NÃO VÃO MAIS
                    # ------------------------------------
                    # Antes ia "candles": dados sempre, com as
                    # 100 velas de CADA um dos 5 pares, a cada
                    # 2 minutos. O painel de cards nunca leu
                    # esse campo — eram cerca de 98% do tamanho
                    # do JSON, puro peso no 4G do aluno.
                    #
                    # Agora só vai para quem pedir, com
                    # ?velas=N, e apenas as N últimas. É a
                    # página do gráfico que usa isso.
                    **(
                        {"candles": dados[-velas_pedidas:]}
                        if velas_pedidas
                        else {}
                    ),

                    "quantidade":
                        len(dados),

                    "sinal":
                        analise.get("sinal"),

                    "status":
                        analise.get("status"),

                    "confianca":
                        analise.get("confianca"),

                    "hora":
                        analise.get("hora"),

                    # expira_em é, para o front, o instante em
                    # que a vela de ENTRADA abre. Como a
                    # entrada foi adiantada, ele acompanha.
                    # Se os dois discordassem, o contador do
                    # card cairia na vela errada.
                    "expira_em":
                        analise_tg.get("entrada_em"),

                    "entrada":
                        analise_tg.get("entrada"),

                    "entrada_em":
                        analise_tg.get("entrada_em"),

                    "rsi":
                        analise.get("rsi"),

                    "mm":
                        analise.get("mm"),

                    "pivo":
                        analise.get("pivo"),

                    "preco":
                        analise.get("preco"),

                    "ema21":
                        analise.get("ema21"),

                    "ema50":
                        analise.get("ema50"),

                    "tendencia":
                        analise.get("tendencia"),

                    "rompimento":
                        analise.get("rompimento"),

                    "pullback":
                        analise.get("pullback"),

                    "fibo":
                        analise.get("fibo"),

                    "fibo_nivel":
                        analise.get("fibo_nivel"),

                    "pontos_call":
                        analise.get("pontos_call"),

                    "pontos_put":
                        analise.get("pontos_put"),

                    "ajuste_historico_call":
                        analise.get("ajuste_historico_call", 0),

                    "ajuste_historico_put":
                        analise.get("ajuste_historico_put", 0),

                    "taxa_historica":
                        analise.get("taxa_historica"),

                    "amostra_historica":
                        analise.get("amostra_historica", 0),

                    "qualidade_sinal":
                        analise.get("qualidade_sinal", "AGUARDANDO"),

                    "motivo_filtro":
                        analise.get("motivo_filtro"),

                })

            except Exception as erro:

                texto_erro = str(erro)

                # Sinais de sessão morta. Sem invalidar aqui, o
                # conectar() continua devolvendo o mesmo cliente
                # quebrado e o erro se repete para sempre.
                sintomas = (
                    "need reconnect",
                    "is_ssl",
                    "EOF occurred",
                    "not connected",
                    "Connection",
                )

                if any(
                    marca.lower() in texto_erro.lower()
                    for marca in sintomas
                ):

                    invalidar_conexao()

                    try:
                        iq = conectar_com_timeout()
                    except Exception:
                        iq = None

                resultados.append({

                    "par":
                        par,

                    "timeframe":
                        "M1",

                    "quantidade":
                        0,

                    "sinal":
                        "AGUARDANDO",

                    "status":
                        "ERRO",

                    # REMENDO 4 — mesmos campos de horário do
                    # PULADO, pelo mesmo motivo.
                    "entrada_em":
                        None,

                    "expira_em":
                        None,

                    "entrada":
                        "--:--",

                    "hora":
                        "--:--",

                    "erro":
                        texto_erro,

                })

        return jsonify({

            "ok": True,

            "fonte":
                "IQ Option",

            "servico":
                "Academy Trading",

            "somente_dados":
                True,

            "operacao":
                False,

            "timeframe":
                "M1",

            "estrategia":
                ESTRATEGIA,

            "resultados":
                resultados,

            "timestamp":
                int(time.time()),

        })

    except Exception as erro:

        global _iq

        _iq = None

        return jsonify({

            "ok": False,

            "fonte":
                "IQ Option",

            "servico":
                "Academy Trading",

            "somente_dados":
                True,

            "operacao":
                False,

            "erro":
                str(erro),

            "tipo_erro":
                type(erro).__name__,

        }), 503



# ============================================================
# TRABALHO AUTOMÁTICO — SINAIS + RESULTADOS
# ============================================================
#
# O navegador antes fazia duas coisas importantes:
#   1) consultava /candles para descobrir sinais novos;
#   2) consultava /resultado/<par> para fechar os sinais.
#
# Isso fazia o Telegram parar quando o navegador era fechado.
# Este worker faz as mesmas chamadas internamente, sem depender
# do navegador. O cron do Render em / apenas mantém o serviço
# acordado; este worker é quem executa o trabalho.
#
# A proteção do SQLite já existente impede sinal duplicado e a
# atualização do resultado só acontece uma vez.
# ============================================================

_WORKER_ATIVO = False
_WORKER_LOCK = threading.Lock()
# Número da "geração" do worker. Se o worker TRAVAR (fica vivo mas
# parado), sobe um novo com número maior e o velho se aposenta
# sozinho na próxima volta, se um dia destravar.
_WORKER_GERACAO = -1

# ------------------------------------------------------------
# UM WORKER SÓ — TRAVA DE ARQUIVO
# ------------------------------------------------------------
# _WORKER_ATIVO é uma variável de memória, e memória NÃO é
# compartilhada entre processos. Se o gunicorn subir com mais
# de um worker, cada um cria o seu loop e o grupo recebe a
# mesma mensagem duas ou três vezes.
#
# A trava abaixo é do sistema de arquivos: só um processo
# consegue segurá-la. Os outros seguem servindo HTTP normal,
# sem worker. Se o dono morrer, o sistema solta a trava e
# outro assume na próxima tentativa.
#
# CUIDADO COM O FORK: um arquivo aberto é HERDADO pelos
# processos filhos. Sem conferir o PID, todo worker nascido de
# um fork acharia que já tem a trava — porque vê o arquivo
# aberto pelo pai — e voltaríamos à duplicata.

ARQUIVO_TRAVA_WORKER = os.path.join(
    DIRETORIO_APP,
    "worker.lock",
)

_trava_worker_aberta = None
_trava_worker_pid = None


def sou_o_dono_do_worker():
    """True só para o processo que conquistou a trava."""

    global _trava_worker_aberta
    global _trava_worker_pid

    pid_atual = os.getpid()

    if (
        _trava_worker_aberta is not None
        and _trava_worker_pid == pid_atual
    ):
        return True

    # Herdada do pai pelo fork: não vale, descarta.
    if _trava_worker_aberta is not None:
        try:
            _trava_worker_aberta.close()
        except Exception:
            pass
        _trava_worker_aberta = None
        _trava_worker_pid = None

    try:

        import fcntl

        arquivo = open(ARQUIVO_TRAVA_WORKER, "w")

        try:
            fcntl.flock(arquivo, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, IOError):
            arquivo.close()
            return False

        arquivo.write(str(pid_atual))
        arquivo.flush()

        # Guardado de propósito para o arquivo NÃO fechar.
        # Fechar solta a trava.
        _trava_worker_aberta = arquivo
        _trava_worker_pid = pid_atual

        print("WORKER: este processo assumiu, pid", pid_atual)
        return True

    except Exception:

        # Sem fcntl ou outro problema: não trava nada, para
        # não deixar o serviço sem worker nenhum.
        return True


# ------------------------------------------------------------
# CONFERÊNCIA AUTOMÁTICA DOS SINAIS PENDENTES
# ------------------------------------------------------------
#
# O DEFEITO QUE ESTAVA AQUI
#
# A busca pegava os 20 pendentes MAIS ANTIGOS primeiro. Só que
# a conferência consegue olhar, no máximo, 100 velas para trás
# (CANDLE_COUNT) — uns 90 minutos. Todo sinal mais velho que
# isso NUNCA vai ter resultado: a vela dele já saiu da janela, e
# a resposta é sempre NAO_ENCONTRADO.
#
# Então o conferidor ficava preso tentando, volta após volta, os
# mesmos 20 sinais mortos no topo da fila, e nunca chegava nos
# novos. Em 26/09 havia 776 sinais parados, e o /historico só
# enxergava uma fração do que o robô realmente produz.
#
# É o mesmo defeito que já foi consertado no sinais.js: uma fila
# que trava no primeiro item que não resolve.
#
# COMO FICOU
#
#   1) Pendentes velhos demais para conferir são APAGADOS.
#      Não há o que fazer com eles; manter só atrapalha.
#   2) A busca só olha dentro da janela que ainda dá para
#      conferir, do mais antigo para o mais novo — os que estão
#      mais perto de expirar vão primeiro.

# Um pouco menos que as 100 velas, para sobrar folga para o G1
# e o G2, que ficam depois da vela de entrada.
JANELA_CONFERENCIA = (CANDLE_COUNT - 10) * TIMEFRAME

# Quantos pendentes conferir por volta do worker (3 minutos).
PENDENTES_POR_VOLTA = max(5, int(os.getenv("PENDENTES_POR_VOLTA", "25")))


def _expirar_pendentes_velhos():
    """Apaga pendentes que já saíram da janela de conferência."""

    if not _DB_PRONTO:
        return 0

    corte = int(time.time()) - JANELA_CONFERENCIA

    try:
        with _db_lock:
            conexao = _conectar_db()
            cur = conexao.execute(
                """
                DELETE FROM historico_sinais
                 WHERE resultado IS NULL
                   AND entrada_em < ?
                """,
                (corte,),
            )
            apagados = cur.rowcount
            conexao.commit()
            conexao.close()
        return apagados or 0
    except Exception:
        return 0


def _buscar_pendentes_worker():
    """Pendentes que ainda dá para conferir: vela fechada e
    dentro da janela de 100 velas."""

    if not _DB_PRONTO:
        return []

    agora = int(time.time())
    fechado_ate = agora - TIMEFRAME
    mais_antigo = agora - JANELA_CONFERENCIA

    try:
        with _db_lock:
            conexao = _conectar_db()
            linhas = conexao.execute(
                """
                SELECT par, entrada_em, sinal
                  FROM historico_sinais
                 WHERE resultado IS NULL
                   AND entrada_em <= ?
                   AND entrada_em >= ?
              ORDER BY entrada_em ASC
                 LIMIT ?
                """,
                (fechado_ate, mais_antigo, PENDENTES_POR_VOLTA),
            ).fetchall()
            conexao.close()

        return [
            (
                str(linha["par"]),
                int(linha["entrada_em"]),
                str(linha["sinal"]).upper(),
            )
            for linha in linhas
            if str(linha["sinal"]).upper() in ("CALL", "PUT")
        ]
    except Exception:
        return []


def _processar_resultados_worker():
    """Fecha automaticamente os sinais pendentes."""

    apagados = _expirar_pendentes_velhos()
    if apagados:
        print(
            "PENDENTES:", apagados,
            "expirados (fora da janela de conferência)."
        )

    for par, entrada_em, sinal in _buscar_pendentes_worker():
        try:
            # Reutiliza exatamente a mesma lógica da rota pública.
            # Assim não criamos uma segunda regra de WIN/LOSS.
            caminho = (
                f"/resultado/{par}"
                f"?inicio={entrada_em}&sinal={sinal}"
            )
            with app.test_request_context(caminho):
                resultado_sinal(par)
        except Exception:
            pass


# ============================================================
# TESTE CRU — FALA DIRETO COM A IQ OPTION
# ============================================================
#
# POR QUE ESTE ARQUIVO EXISTE
#
# O /diagnostico mostra o ESTADO do robô. Ele já disse tudo o
# que sabia: a conexão trava e não volta. Mas ele não consegue
# dizer POR QUÊ, porque a biblioteca da IQ Option engole o
# motivo e fica pendurada.
#
# Esta rota pula a biblioteca inteira. Ela conversa com o
# endereço de login da corretora usando HTTP puro — o mesmo
# endereço que a biblioteca usa por dentro. A resposta vem
# limpa, em texto, na tela.
#
# Também pula o cadeado, o freio e o pool de threads. Nada
# aqui depende do resto do app. Se o robô estiver todo
# travado, esta página continua respondendo.
#
# COMO INSTALAR
#
#   Cole no final do app.py, junto com o diagnóstico, ANTES
#   do "if __name__ == "__main__":".
#
# COMO USAR
#
#   /teste-cru          -> alcance + login direto (uns 20 s)
#   /teste-cru?lib=1    -> testa a biblioteca (uns 25 s)
#
#   Rode primeiro sem ?lib=1. É o teste que responde a
#   pergunta.
#
# SOBRE SEGURANÇA
#
#   A página nunca mostra sua senha, e apaga o ssid (a chave
#   da sessão) da resposta antes de exibir. Mesmo assim ela
#   revela se o login funciona — apague esta rota do app.py
#   quando terminar o conserto.
# ============================================================


def _sem_segredo(dados):
    """Tira da resposta qualquer coisa que seja chave de acesso.

    A resposta de um login bem-sucedido traz o ssid, que é a
    sessão inteira. Quem pegar isso entra na conta. Não pode
    aparecer numa página aberta.
    """

    if not isinstance(dados, dict):
        return dados

    limpo = {}

    for chave, valor in dados.items():

        nome = str(chave).lower()

        if any(
            marca in nome
            for marca in ("ssid", "token", "session", "cookie")
        ):
            limpo[chave] = "[escondido]"
        elif isinstance(valor, dict):
            limpo[chave] = _sem_segredo(valor)
        else:
            limpo[chave] = valor

    return limpo


def _teste_alcance():
    """A corretora atende o Render? Só isso, sem login."""

    inicio = time.time()

    try:

        resposta = requests.get(
            "https://iqoption.com/",
            timeout=8,
            headers={"User-Agent": "Mozilla/5.0"},
        )

        duracao = round(time.time() - inicio, 1)
        texto = (resposta.text or "")[:400].lower()

        bloqueio = any(
            marca in texto
            for marca in (
                "access denied",
                "cloudflare",
                "forbidden",
                "blocked",
                "not available in your",
            )
        )

        if resposta.status_code == 403 or bloqueio:
            return {
                "titulo": "A corretora atende este servidor?",
                "estado": "ruim",
                "resumo": (
                    "Respondeu, mas com cara de bloqueio "
                    "(código " + str(resposta.status_code) + ")."
                ),
                "linhas": [
                    ("Tempo", str(duracao) + " s"),
                    ("Código HTTP", str(resposta.status_code)),
                ],
                "acao": (
                    "A IQ Option provavelmente bloqueou o IP do "
                    "Render. Não tem conserto no código: seria "
                    "preciso outro servidor."
                ),
            }

        return {
            "titulo": "A corretora atende este servidor?",
            "estado": "ok",
            "resumo": "Sim, respondeu normal.",
            "linhas": [
                ("Tempo", str(duracao) + " s"),
                ("Código HTTP", str(resposta.status_code)),
            ],
            "acao": None,
        }

    except Exception as erro:

        duracao = round(time.time() - inicio, 1)

        return {
            "titulo": "A corretora atende este servidor?",
            "estado": "ruim",
            "resumo": "Não respondeu em " + str(duracao) + " s.",
            "linhas": [
                ("Tipo do erro", type(erro).__name__),
                ("Erro", str(erro)[:250]),
            ],
            "acao": (
                "Se nem a página inicial responde, o Render não "
                "alcança a IQ Option. É bloqueio de rede."
            ),
        }


def _teste_login_direto():
    """Faz o login por HTTP puro e mostra a resposta da corretora.

    É ESTE o teste que responde a pergunta. A biblioteca chama
    exatamente este endereço; a diferença é que aqui a resposta
    aparece em vez de sumir.
    """

    email = os.getenv("IQ_EMAIL") or ""
    senha = os.getenv("IQ_PASSWORD") or ""

    if not email or not senha:
        return {
            "titulo": "Login direto (sem a biblioteca)",
            "estado": "ruim",
            "resumo": "Falta e-mail ou senha no Render.",
            "linhas": [
                ("IQ_EMAIL", "ok" if email else "FALTANDO"),
                ("IQ_PASSWORD", "ok" if senha else "FALTANDO"),
            ],
            "acao": "Configure em Environment, no painel do Render.",
        }

    inicio = time.time()

    try:

        resposta = requests.post(
            "https://auth.iqoption.com/api/v2/login",
            json={"identifier": email, "password": senha},
            timeout=12,
            headers={
                "User-Agent": "Mozilla/5.0",
                "Content-Type": "application/json",
            },
        )

        duracao = round(time.time() - inicio, 1)

    except Exception as erro:

        duracao = round(time.time() - inicio, 1)

        return {
            "titulo": "Login direto (sem a biblioteca)",
            "estado": "ruim",
            "resumo": "Nem chegou a receber resposta, em " + str(duracao) + " s.",
            "linhas": [
                ("Tipo do erro", type(erro).__name__),
                ("Erro", str(erro)[:250]),
            ],
            "acao": (
                "Sem resposta nenhuma aponta para bloqueio de "
                "rede, não para senha errada."
            ),
        }

    try:
        dados = _sem_segredo(resposta.json())
        texto_resposta = json.dumps(dados, ensure_ascii=False)[:400]
    except Exception:
        texto_resposta = (resposta.text or "")[:400]
        dados = {}

    codigo = str(resposta.status_code)
    marca = (str(dados.get("code") or "") + " " + texto_resposta).lower()

    # ------------------------------------------------------
    # LEITURA DA RESPOSTA
    # ------------------------------------------------------
    # Cada caso tem um conserto diferente, por isso vale
    # separar em vez de só mostrar o texto cru.

    if resposta.status_code == 200 and "ssid" in texto_resposta.lower():
        estado = "ok"
        resumo = "A conta entrou. E-mail e senha estão certos."
        acao = (
            "Então o problema NÃO é a conta. É a biblioteca ou o "
            "IP do Render. Rode /teste-cru?lib=1 agora."
        )

    elif "2fa" in marca or "token_required" in marca or "verify" in marca:
        estado = "ruim"
        resumo = "A conta pede verificação em duas etapas."
        acao = (
            "É isto. O robô não sabe digitar código de SMS e "
            "fica esperando para sempre. Entre na IQ Option, "
            "vá em segurança e desligue a verificação em duas "
            "etapas para esta conta."
        )

    elif "invalid_credentials" in marca or resposta.status_code == 401:
        estado = "ruim"
        resumo = "A corretora recusou: e-mail ou senha errados."
        acao = (
            "Corrija IQ_PASSWORD no Render. Atenção a espaço "
            "sobrando no começo ou no fim ao colar."
        )

    elif resposta.status_code == 429:
        estado = "espera"
        resumo = "Tentativas demais. A corretora pediu para esperar."
        acao = "Espere uns 30 minutos antes de tentar de novo."

    elif resposta.status_code == 403:
        estado = "ruim"
        resumo = "Acesso proibido para este servidor."
        acao = (
            "Bloqueio de IP. O código está certo; o Render é "
            "que não é bem-vindo."
        )

    else:
        estado = "ruim"
        resumo = "Resposta fora do esperado."
        acao = "Me mande o texto da resposta que está abaixo."

    return {
        "titulo": "Login direto (sem a biblioteca)",
        "estado": estado,
        "resumo": resumo,
        "linhas": [
            ("Tempo", str(duracao) + " s"),
            ("Código HTTP", codigo),
            ("Resposta da corretora", texto_resposta),
        ],
        "acao": acao,
    }


def _teste_biblioteca():
    """Roda o connect() da biblioteca numa thread solta.

    Não usa o pool do app: se travar, trava sozinho e não tira
    vaga de ninguém. A thread é abandonada, como já acontece
    hoje — a diferença é que aqui a gente VÊ acontecer.
    """

    email = os.getenv("IQ_EMAIL") or ""
    senha = os.getenv("IQ_PASSWORD") or ""

    caixa = {}

    def _tentar():
        try:
            cliente = IQ_Option(email, senha)
            ok, motivo = cliente.connect()
            caixa["ok"] = bool(ok)
            caixa["motivo"] = str(motivo)
        except Exception as erro:
            caixa["erro"] = type(erro).__name__ + ": " + str(erro)[:250]

    inicio = time.time()

    thread = threading.Thread(target=_tentar, daemon=True)
    thread.start()
    thread.join(timeout=22)

    duracao = round(time.time() - inicio, 1)

    if thread.is_alive():
        return {
            "titulo": "Login pela biblioteca",
            "estado": "ruim",
            "resumo": (
                "Travou. Passaram " + str(duracao) + " s e a "
                "biblioteca não voltou nem com erro."
            ),
            "linhas": [("Situação", "thread abandonada, ainda pendurada")],
            "acao": (
                "Se o login direto acima funcionou e este travou, "
                "o problema está na biblioteca, não na sua conta."
            ),
        }

    if caixa.get("erro"):
        return {
            "titulo": "Login pela biblioteca",
            "estado": "ruim",
            "resumo": "Deu erro em " + str(duracao) + " s.",
            "linhas": [("Erro", caixa["erro"])],
            "acao": None,
        }

    return {
        "titulo": "Login pela biblioteca",
        "estado": "ok" if caixa.get("ok") else "ruim",
        "resumo": (
            "Conectou em " + str(duracao) + " s."
            if caixa.get("ok")
            else "Não conectou, mas respondeu."
        ),
        "linhas": [
            ("Conectou", "sim" if caixa.get("ok") else "não"),
            ("Motivo dado", str(caixa.get("motivo"))[:250]),
        ],
        "acao": (
            None
            if caixa.get("ok")
            else "Copie o motivo acima e me mande."
        ),
    }


_CSS_CRU = """
body { margin:0; padding:24px 16px 64px; background:#fbfbfa; color:#15202b;
  font:17px/1.5 -apple-system,"Segoe UI",Roboto,sans-serif; }
.wrap { max-width:640px; margin:0 auto; }
h1 { font-size:26px; margin:0 0 4px; font-weight:650; }
.quando { color:#6b7883; margin:0 0 24px; font-size:15px; }
.peca { border-left:5px solid #c8d0d6; padding:2px 0 2px 16px; margin:0 0 26px; }
.peca.ok { border-left-color:#0f7b3f; }
.peca.espera { border-left-color:#a8740a; }
.peca.ruim { border-left-color:#b3261e; }
.peca h2 { font-size:19px; margin:0 0 2px; font-weight:620; }
.estado { font-weight:640; font-size:15px; }
.ok .estado { color:#0f7b3f; }
.espera .estado { color:#a8740a; }
.ruim .estado { color:#b3261e; }
.resumo { margin:4px 0 12px; }
table { width:100%; border-collapse:collapse; }
td { padding:6px 0; vertical-align:top; border-top:1px solid #ebe9e5; }
td.rot { color:#6b7883; width:38%; padding-right:12px; font-size:15px; }
td.val { word-break:break-word; }
.acao { margin:12px 0 0; padding:10px 12px; background:#f1f0ec;
  border-radius:6px; font-size:15px; }
a.botao { display:inline-block; margin:0 10px 22px 0; padding:10px 16px;
  background:#15202b; color:#fff; text-decoration:none; border-radius:6px;
  font-size:15px; }
a.botao.claro { background:#fff; color:#15202b; border:1px solid #c8d0d6; }
"""


@app.get("/teste-cru")
def teste_cru():

    bloqueio = _exigir_admin()
    if bloqueio:
        return bloqueio

    import html as _html

    testar_lib = request.args.get("lib") == "1"

    blocos = []

    try:
        if testar_lib:
            blocos.append(_teste_biblioteca())
        else:
            blocos.append(_teste_alcance())
            blocos.append(_teste_login_direto())
    except Exception as erro:
        blocos.append({
            "titulo": "Falha no próprio teste",
            "estado": "ruim",
            "resumo": "O teste quebrou antes de terminar.",
            "linhas": [("Erro", str(erro)[:250])],
            "acao": None,
        })

    if request.args.get("json") == "1":
        return jsonify({"ok": True, "blocos": blocos})

    palavras = {"ok": "tudo certo", "espera": "atenção", "ruim": "problema"}

    partes = [
        "<!doctype html><html lang='pt-BR'><head><meta charset='utf-8'>",
        "<meta name='viewport' content='width=device-width,initial-scale=1'>",
        "<title>Teste direto na corretora</title><style>",
        _CSS_CRU,
        "</style></head><body><div class='wrap'>",
        "<h1>Teste direto na corretora</h1>",
        "<p class='quando'>Gerado em ",
        datetime.now(tz=FUSO_BR).strftime("%d/%m %H:%M:%S"),
        "</p>",
        "<p><a class='botao' href='/teste-cru'>Refazer</a>",
        "<a class='botao claro' href='/teste-cru?lib=1'>Testar a biblioteca</a></p>",
    ]

    for bloco in blocos:

        estado = bloco.get("estado", "espera")

        partes.append("<div class='peca " + estado + "'>")
        partes.append("<h2>" + _html.escape(bloco["titulo"]) + "</h2>")
        partes.append(
            "<p class='estado'>" + palavras.get(estado, "?") + "</p>"
        )
        partes.append(
            "<p class='resumo'>" + _html.escape(bloco.get("resumo") or "") + "</p>"
        )
        partes.append("<table>")

        for rotulo, valor in bloco.get("linhas", []):
            partes.append(
                "<tr><td class='rot'>"
                + _html.escape(str(rotulo))
                + "</td><td class='val'>"
                + _html.escape(str(valor))
                + "</td></tr>"
            )

        partes.append("</table>")

        if bloco.get("acao"):
            partes.append(
                "<p class='acao'>" + _html.escape(bloco["acao"]) + "</p>"
            )

        partes.append("</div>")

    partes.append("</div></body></html>")

    return "".join(partes)


# ------------------------------------------------------------
# MERCADO ABERTO NO TELEGRAM (segunda a sexta)
# ------------------------------------------------------------
# Antes o worker chamava SEMPRE "?mercado=otc". Era por isso
# que o grupo só recebia sinal OTC: o mercado aberto nunca
# chegava a ser analisado.
#
# Isso também deixava de fora os pares que NÃO têm versão OTC
# na IQ Option — AUDUSD, USDCAD, AUDJPY, EURCAD, GBPAUD,
# CADJPY e EURAUD só existem no Forex normal.
#
# ALTERNÂNCIA, NÃO SOMA
#
# Uma volta OTC, a volta seguinte Forex. Poderia ser os dois
# na mesma volta, mas isso dobraria o tempo de conexão em cada
# ciclo — e a conexão com a corretora é UMA só, dividida com o
# painel do site. Alternando, o custo por volta continua igual
# ao de hoje.
#
# O preço disso: cada mercado é olhado a cada 6 minutos em vez
# de 3. Como o grupo já espera 3 minutos entre sinais e trava
# durante a sequência de gale, na prática quase não se perde
# entrada.

# ---- Busca da lista de ativos ----
#
# A corretora leva ~30s para devolver a lista de opcoes digitais.
# Guardamos a thread entre uma chamada e outra para nao jogar o
# trabalho fora quando o tempo estoura.

# Quanto a rota /ativos espera pela lista da corretora.
#
# Era 25, e a biblioteca leva uns 30 ("get_digital_underlying_list_data
# late 30 sec" no log). Ou seja: desistia SEMPRE, e a lista
# quase nunca saía — a pessoa recarregava cinco vezes e via a
# mesma mensagem de demora.
#
# Agora 45. Cabe porque o Start Command do Render está com
# --timeout 120: o gunicorn só mata a resposta depois de dois
# minutos, então há folga de sobra.
#
# A thread continua sendo guardada entre uma chamada e outra,
# então mesmo estourando o resultado fica pronto para a
# próxima visita.
ATIVOS_TIMEOUT = max(
    20,
    min(90, int(os.getenv("ATIVOS_TIMEOUT", "45")))
)

_ativos_futuro = None


class _AtivosProntos(Exception):
    """A lista ja estava pronta de uma chamada anterior."""

    def __init__(self, dados):
        super().__init__("lista pronta")
        self.dados = dados


_worker_proximo_mercado = "forex"

# Quando o Forex volta todo fechado, não adianta insistir de 6
# em 6 minutos. Descansa e volta a tentar depois.
_forex_fechado_ate = 0

FOREX_DESCANSO = 1800


# ------------------------------------------------------------
# HORÁRIO DO FOREX (informado pelo produtor)
# ------------------------------------------------------------
# Regra em horário de Brasília:
#
#   (pedido do produtor, dez/2026)
#   domingo          -> OTC, e Forex a partir das 22h
#   segunda a quinta -> Forex até 15h, OTC das 15h às 22h,
#                       Forex de novo a partir das 22h
#   sexta            -> Forex até as 15h, depois OTC
#   sábado           -> OTC o dia todo
#
# Fora do Forex o robô fica no OTC, que roda 24 horas.
#
# Se a corretora responder MERCADO FECHADO no meio da semana,
# o robô vai sozinho para o OTC por 30 min (FOREX_DESCANSO).
# OTC reserva (OTC entrar quando o Forex fica sem sinal) está
# DESLIGADO: madrugada é só Forex. Para ligar, ver
# (OTC_RESERVA_MIN).
#
# As três horas ficam em variáveis de ambiente para você poder
# ajustar no Render sem mexer em código:
#   FOREX_FECHA_HORA   = hora que o Forex sai (seg a sex, padrão 15)
#   FOREX_ABRE_HORA    = hora que o Forex volta (seg a qui, padrão 22)
#   FOREX_DOMINGO_HORA = hora que o Forex volta no DOMINGO (padrão 22)
FOREX_FECHA_HORA = max(0, min(23, int(
    os.getenv("FOREX_FECHA_HORA", "15")
)))

FOREX_ABRE_HORA = max(0, min(23, int(
    os.getenv("FOREX_ABRE_HORA", "22")
)))

FOREX_DOMINGO_HORA = max(0, min(23, int(
    os.getenv("FOREX_DOMINGO_HORA", "22")
)))


def _forex_no_horario():
    """O Forex aberto costuma estar funcionando agora?

    ISTO É UM FILTRO, NÃO A VERDADE FINAL
    -------------------------------------
    Serve só para não gastar conexão tentando num horário em
    que o mercado certamente está fechado. Quem confirma de
    verdade é a própria corretora: em _processar_sinais_worker,
    se TODOS os pares voltarem MERCADO FECHADO, o Forex entra
    em descanso mesmo que a tabela aqui diga que está aberto.

    Ou seja: a tabela pode errar para mais, nunca para menos.
    Se um dia a corretora mudar o horário, o robô descobre
    sozinho — e você ajusta FOREX_FECHA_HORA e FOREX_ABRE_HORA
    no Render quando puder.
    """

    try:
        agora = datetime.now(tz=FUSO_BR)
    except Exception:
        return True

    dia = agora.weekday()   # 0 = segunda ... 6 = domingo
    hora = agora.hour

    if dia == 5:                        # sábado: fechado
        return False

    if dia == 6:                        # domingo: Forex a partir das 22h
        return hora >= FOREX_DOMINGO_HORA

    if dia == 4:                        # sexta: Forex até as 15h
        return hora < FOREX_FECHA_HORA

    # Segunda a quinta: Forex até 15h, OTC das 15h às 22h,
    # Forex de novo a partir das 22h.
    return hora < FOREX_FECHA_HORA or hora >= FOREX_ABRE_HORA


# ------------------------------------------------------------
# CRIPTO NO TELEGRAM
# ------------------------------------------------------------
# A cripto roda 24 horas e entra no rodízio do grupo, uma volta
# sim, uma volta não. Para tirar do Telegram sem mexer no código:
# CRIPTO_NO_TELEGRAM=0 no Render. O site continua mostrando
# cripto de qualquer jeito — lá cada painel pede o seu mercado.
# Padrão DESLIGADO desde nov/2026: o produtor decidiu tirar a
# cripto do grupo, porque os preços da cripto OTC variam entre
# corretoras e o resultado não batia com o gráfico do aluno.
# Para voltar: CRIPTO_NO_TELEGRAM=1 no Render.
CRIPTO_NO_TELEGRAM = os.getenv("CRIPTO_NO_TELEGRAM", "0") == "1"

_turno_cripto = False

# ------------------------------------------------------------
# OTC RESERVA (dez/2026)
# ------------------------------------------------------------
# De madrugada o Forex fica parado (sessão da Ásia) e quase não
# dá sinal: o grupo chegava a ficar 30 a 45 min sem nada.
#
# Agora: com o Forex aberto, o robô procura no Forex. SÓ DE
# MADRUGADA (0h às 6h, OTC_RESERVA_DE / OTC_RESERVA_ATE), se passar
# OTC_RESERVA_MIN minutos (padrão 6, contados do último sinal
# enviado; a operação em andamento não conta) sem nenhum sinal no grupo,
# ele passa a alternar: uma volta Forex, uma volta OTC, até sair
# um sinal. Saiu o sinal, volta a ser só Forex.
#
# Pausa do anti-loss continua valendo (nada sai durante a pausa).
# Para desligar: OTC_RESERVA_MIN=0 no Render.
# DESLIGADO por padrão (17/12/2026): o produtor quer madrugada SÓ
# Forex. Para ligar de novo: OTC_RESERVA_MIN=6 no Render.
OTC_RESERVA_MIN = max(0, int(os.getenv("OTC_RESERVA_MIN", "0")))

# SÓ DE MADRUGADA (pedido do produtor, 17/12/2026): no horário do
# Forex de dia o grupo recebe SÓ Forex. A reserva vale das
# OTC_RESERVA_DE até as OTC_RESERVA_ATE horas (padrão 0h às 6h).
OTC_RESERVA_DE = max(0, min(23, int(os.getenv("OTC_RESERVA_DE", "0"))))
OTC_RESERVA_ATE = max(0, min(24, int(os.getenv("OTC_RESERVA_ATE", "6"))))

_turno_reserva = False


def _otc_reserva_ligada():
    """Faz OTC_RESERVA_MIN minutos ou mais que não sai sinal no grupo?
    (só de madrugada)"""

    if OTC_RESERVA_MIN <= 0:
        return False

    hora = datetime.now(tz=FUSO_BR).hour
    if OTC_RESERVA_DE <= OTC_RESERVA_ATE:
        na_faixa = OTC_RESERVA_DE <= hora < OTC_RESERVA_ATE
    else:                           # ex.: 22h até 6h (passa da meia-noite)
        na_faixa = hora >= OTC_RESERVA_DE or hora < OTC_RESERVA_ATE
    if not na_faixa:
        return False

    aberta = _sequencia_aberta
    if aberta:
        # Tem operação rolando (entrada + G1 + G2): não é "sem sinal".
        # Trava velha, que já passou do G2, não conta.
        try:
            fim = (int(aberta.get("entrada_em") or 0)
                   + 3 * int(aberta.get("duracao") or TIMEFRAME)
                   + SEQUENCIA_FOLGA)
        except Exception:
            fim = 0
        if time.time() < fim:
            return False

    ultima = _ultima_entrada_enviada or 0
    return time.time() - ultima >= OTC_RESERVA_MIN * 60


def _mercado_da_vez():
    """Decide qual mercado o worker analisa nesta volta.

    DUAS REGRAS, UMA EM CIMA DA OUTRA
    ---------------------------------

    1) Mercado principal: Forex OU OTC, nunca os dois.

           Forex aberto  ->  Forex
           Forex fechado ->  OTC

       Isso vem do pedido do produtor: o OTC cobre o fim de
       semana e a faixa das 15h às 22h, e some do grupo quando o
       mercado real está funcionando.

    2) Cripto alterna com o mercado principal:

           volta 1 -> principal (Forex ou OTC)
           volta 2 -> cripto
           volta 3 -> principal
           ...

    ANTES A CRIPTO NUNCA IA PARA O GRUPO
    ------------------------------------
    A regra 1 foi escrita sem pensar na cripto, e ela ficou de
    fora: o site mostrava as nove moedas, mas o robô do Telegram
    só conhecia Forex e OTC.

    POR QUE NÃO VIRA BAGUNÇA
    ------------------------
    O robô já trava UMA OPERAÇÃO POR VEZ no grupo
    (pode_enviar_sinal_agora + _sequencia_aberta). Enquanto um
    sinal não fecha o resultado, nenhum outro sai — seja do
    mercado que for. A alternância só decide QUEM é analisado em
    cada volta; o grupo continua recebendo uma coisa de cada vez.

    O PREÇO
    -------
    Cada mercado passa a ser olhado a cada 6 minutos em vez de 3.
    Como a sequência de gale já leva 3 minutos, na prática quase
    não se perde entrada.
    """

    global _worker_proximo_mercado, _turno_cripto, _turno_reserva

    # Regra 1: qual é o mercado principal agora?
    if not _forex_no_horario():
        principal = "otc"
    elif time.time() < _forex_fechado_ate:
        # A tabela diz aberto, mas a corretora respondeu MERCADO
        # FECHADO na última tentativa. Ela manda mais que a tabela.
        principal = "otc"
    elif _otc_reserva_ligada():
        # OTC RESERVA: Forex parado há muito tempo sem sinal.
        # Alterna uma volta Forex, uma volta OTC.
        _turno_reserva = not _turno_reserva
        principal = "otc" if _turno_reserva else "forex"
    else:
        _turno_reserva = False
        principal = "forex"

    # Regra 2: alterna com a cripto.
    if CRIPTO_NO_TELEGRAM and PARES_ACOES:
        _turno_cripto = not _turno_cripto
        escolhido = "acoes" if _turno_cripto else principal
    else:
        escolhido = principal

    # Mostra no /diagnostico. "acoes" é o nome interno da cripto.
    _worker_proximo_mercado = (
        "cripto" if escolhido == "acoes" else escolhido
    )

    return escolhido


def _ler_json_resposta(resposta):
    """Lê o JSON de uma resposta do Flask.

    A rota pode devolver a resposta sozinha ou uma tupla
    (resposta, código). Trata os dois casos.
    """

    if isinstance(resposta, tuple):
        resposta = resposta[0]

    try:
        return resposta.get_json()
    except Exception:
        return None


# ------------------------------------------------------------
# MAIS PARES POR VOLTA (dez/2026)
# ------------------------------------------------------------
# Antes o worker olhava só 5 pares por minuto (o grupo da rotação
# de 3 min). Com 15 pares no Forex, muita entrada boa passava sem
# ninguém ver, e o grupo recebia uns 5 sinais por hora.
#
# Agora olha WORKER_PARES_POR_VOLTA pares por minuto (padrão 10),
# em lotes de 5 (o limite seguro de cada busca), girando pela
# lista inteira: no Forex cada par é olhado a cada 1,5 min.
# O site continua com a rotação dele, não muda nada lá.
#
# Para voltar como era: WORKER_PARES_POR_VOLTA=5 no Render.
WORKER_PARES_POR_VOLTA = max(5, min(15, int(
    os.getenv("WORKER_PARES_POR_VOLTA", "10")
)))

_worker_indice_pares = {}


def _pares_da_volta(mercado):
    """Próximos pares do mercado para o worker olhar nesta volta."""

    if mercado == "forex":
        lista = PARES_FOREX
    elif mercado == "acoes":
        lista = PARES_ACOES
    else:
        lista = PARES

    lista = list(lista or [])
    if not lista:
        return []

    total = len(lista)
    quantos = min(WORKER_PARES_POR_VOLTA, total)
    inicio = _worker_indice_pares.get(mercado, 0) % total
    _worker_indice_pares[mercado] = (inicio + quantos) % total

    return [lista[(inicio + k) % total] for k in range(quantos)]


def _processar_sinais_worker():
    """Executa a mesma análise de pares usada pelo painel.

    Alterna entre OTC e mercado aberto, para o Telegram deixar
    de ser só OTC. Olha WORKER_PARES_POR_VOLTA pares por volta,
    em lotes de 5.
    """

    mercado = _mercado_da_vez()
    pares_volta = _pares_da_volta(mercado)

    if pares_volta:
        lotes = [pares_volta[i:i + 5] for i in range(0, len(pares_volta), 5)]
    else:
        lotes = [[]]                # sem lista: deixa a rota decidir

    resultados = []

    for numero, lote in enumerate(lotes):

        # A entrada precisa de tempo de aviso. Se o primeiro lote
        # demorou e o minuto já vai longe, o resto fica para a
        # próxima volta (o sinal nasceria em cima da hora).
        if numero > 0 and time.time() % 60 > 40:
            break

        url = "/candles?mercado=" + mercado
        if lote:
            url += "&pares=" + ",".join(lote)

        # Marca: esta chamada é do worker, pode mandar para o grupo.
        _contexto_tg.worker = True
        try:
            with app.test_request_context(url):
                resposta = candles()
        except Exception:
            continue
        finally:
            _contexto_tg.worker = False

        dados_lote = _ler_json_resposta(resposta) or {}
        resultados_lote = dados_lote.get("resultados") or []
        resultados.extend(resultados_lote)

        # Forex: se o primeiro lote veio TODO fechado, nem busca o resto.
        if (
            mercado == "forex"
            and resultados_lote
            and all(
                str(item.get("status") or "").startswith("MERCADO FECHADO")
                for item in resultados_lote
            )
        ):
            break

    if mercado != "forex":
        return

    # HORÁRIO DE PREGÃO SEM TABELA FIXA
    #
    # Em vez de chutar o horário de abertura e fechamento (que
    # muda com o horário de verão dos Estados Unidos), a gente
    # simplesmente OLHA a resposta: se todos os pares voltaram
    # MERCADO FECHADO, o pregão não está aberto.
    #
    # Nesse caso o Forex descansa 30 minutos e o worker fica
    # só no OTC — sem gastar conexão à toa.
    global _forex_fechado_ate

    if not resultados:
        return

    fechados = [
        item for item in resultados
        if str(item.get("status") or "").startswith(
            "MERCADO FECHADO"
        )
    ]

    if len(fechados) == len(resultados):

        _forex_fechado_ate = time.time() + FOREX_DESCANSO

        print(
            "WORKER: mercado aberto fechado agora — "
            "só OTC pelos próximos",
            FOREX_DESCANSO // 60,
            "min.",
        )


# ============================================================
# RELATÓRIO DE SESSÃO (de 6 em 6 horas)
# ============================================================
#
# Quatro sessões por dia, no horário do Brasil:
#
#   MADRUGADA  00:00 - 06:00
#   MANHÃ      06:00 - 12:00
#   TARDE      12:00 - 18:00
#   NOITE      18:00 - 24:00
#
# Assim que uma sessão fecha, o grupo recebe a lista do que
# aconteceu nela e o placar do período.
#
# QUAL RESULTADO ENTRA NA LISTA
#
# O que o grupo VIU: resultado_final, com o gale considerado.
# Um WIN 1G aparece como ✅, porque foi assim que o aluno
# acompanhou. Sinais gravados antes desta versão não têm esse
# campo — nesses casos usamos o m1, que é o que existe.
#
# Isto NÃO é a taxa da estratégia. A estratégia é medida pelo
# m1, em /historico. São duas perguntas diferentes, e o rodapé
# do relatório diz isso em voz alta.
#
# Para desligar: RELATORIO_SESSAO=0 no Render.

# DESLIGADO por padrão (dez/2026): o grupo agora recebe só as imagens
# de resultado (cada hora das 9h às 21h + total do dia às 21h).
# Para voltar o relatório em texto: RELATORIO_SESSAO=1 no Render.
RELATORIO_SESSAO = os.getenv("RELATORIO_SESSAO", "0") == "1"

# Telegram corta mensagem em 4096 caracteres. Com sessão cheia a
# lista estoura, então mostramos as últimas e avisamos quantas
# ficaram de fora.
RELATORIO_MAX_LINHAS = 40

# ESPERA DEPOIS QUE A SESSÃO FECHA
#
# Antes o relatório saía às 12:00:02, logo na virada. Só que um
# sinal com entrada às 11:58 ainda estava no G1 ou no G2 — sem
# resultado no banco. Ele ficava FORA do relatório e, como a chave
# já tinha sido marcada, nunca mais aparecia.
#
# Agora o relatório espera:
#   - pelo menos RELATORIO_ESPERA_SEG depois do fim da sessão
#     (padrão 600 = 10 min: entrada + G1 + G2 + folga);
#   - e, se ainda houver sinal DO GRUPO sem resultado, espera mais,
#     até RELATORIO_ESPERA_MAX_SEG (padrão 1800 = 30 min). Passou
#     disso, manda com o que tem, para o relatório não sumir.
RELATORIO_ESPERA_SEG = max(0, int(os.getenv("RELATORIO_ESPERA_SEG", "600")))
RELATORIO_ESPERA_MAX_SEG = max(
    RELATORIO_ESPERA_SEG,
    int(os.getenv("RELATORIO_ESPERA_MAX_SEG", "1800")),
)

NOMES_SESSAO = ["MADRUGADA", "MANHÃ", "TARDE", "NOITE"]


def _sessao_recem_fechada(agora=None):
    """Devolve (inicio, fim, nome, chave) da última sessão fechada.

    Chamado a cada volta do worker. Como a chave inclui a data e o
    nome, e ela é gravada no banco, o relatório sai uma vez só —
    mesmo que o worker rode dezenas de vezes dentro da sessão, e
    mesmo que o servidor reinicie no meio.
    """

    agora = agora or datetime.now(tz=FUSO_BR)

    # Em qual sessão estamos agora (0 a 3).
    atual = agora.hour // 6

    # A que acabou de fechar é a anterior. Às 00:30 a fechada é a
    # NOITE de ONTEM — por isso o recuo de um dia aqui.
    indice = atual - 1
    dia = agora.date()

    if indice < 0:
        indice = 3
        dia = (agora - timedelta(days=1)).date()

    inicio = datetime(
        dia.year, dia.month, dia.day,
        indice * 6, 0, 0, tzinfo=FUSO_BR,
    )

    fim = inicio + timedelta(hours=6)

    nome = NOMES_SESSAO[indice]
    chave = f"{dia.isoformat()}|{nome}"

    return int(inicio.timestamp()), int(fim.timestamp()), nome, chave


def _marcar_relatorio_enviado(chave):
    """True só na PRIMEIRA vez que esta chave aparece.

    É o INSERT OR IGNORE que garante o envio único: a segunda
    tentativa não altera linha nenhuma e devolve False.
    """

    if not _DB_PRONTO:
        return False

    try:

        with _db_lock:

            conexao = _conectar_db()

            cursor = conexao.execute(
                "INSERT OR IGNORE INTO relatorios_enviados "
                "(chave, enviado_em) VALUES (?, ?)",
                (str(chave), int(time.time())),
            )

            conexao.commit()
            novo = cursor.rowcount > 0
            conexao.close()

        return novo

    except Exception:

        return False


def _buscar_operacoes_da_sessao(inicio, fim):
    """Sinais com resultado dentro da janela, em ordem de horário."""

    if not _DB_PRONTO:
        return []

    try:

        with _db_lock:

            conexao = _conectar_db()

            linhas = conexao.execute(
                """
                SELECT par, entrada_em, sinal, resultado,
                       resultado_final, etapa_final
                  FROM historico_sinais
                 WHERE entrada_em >= ?
                   AND entrada_em <  ?
                   AND resultado IN ('WIN', 'LOSS')
                   -- 16/11/2026: só o que FOI AO GRUPO. Antes entravam
                   -- também os sinais do painel do site e os que
                   -- ficaram na fila (o grupo nunca viu), e o
                   -- relatório mostrava 3 sinais no mesmo minuto.
                   AND avisado_tg = 1
              ORDER BY entrada_em ASC
                """,
                (int(inicio), int(fim)),
            ).fetchall()

            conexao.close()

        return [dict(linha) for linha in linhas]

    except Exception:

        return []


def _pendentes_do_grupo_na_sessao(inicio, fim):
    """Quantos sinais que FORAM AO GRUPO nesta sessão ainda estão
    sem resultado (a sequência de gale ainda não fechou)."""

    if not _DB_PRONTO:
        return 0

    try:
        with _db_lock:
            conexao = _conectar_db()
            linha = conexao.execute(
                """
                SELECT COUNT(*) AS n FROM historico_sinais
                 WHERE entrada_em >= ?
                   AND entrada_em <  ?
                   AND avisado_tg = 1
                   AND resultado IS NULL
                """,
                (int(inicio), int(fim)),
            ).fetchone()
            conexao.close()
        return int(linha["n"] or 0) if linha else 0
    except Exception:
        return 0


def montar_relatorio_sessao(operacoes, nome, inicio, fim):
    """Texto do relatório. Devolve None quando não há o que contar."""

    if not operacoes:
        return None

    linhas = []
    wins = 0
    losses = 0
    # Conta separada: só a vela de ENTRADA (sem gale). É esta que
    # diz se a estratégia ganha ou perde dinheiro.
    entrada_win = 0
    entrada_total = 0
    por_etapa = {0: 0, 1: 0, 2: 0}

    for op in operacoes:

        # O que o grupo viu. Sinal antigo não tem o campo: cai no m1.
        final = op.get("resultado_final") or op.get("resultado")

        m1 = op.get("resultado")
        if m1 in ("WIN", "LOSS"):
            entrada_total += 1
            if m1 == "WIN":
                entrada_win += 1

        # Empate não é vitória nem derrota: fica fora da conta, mas
        # aparece na lista para o aluno reconhecer a operação dele.
        if final == "WIN":
            marca = "✅"
            wins += 1
        elif final == "EMPATE":
            marca = "➖"
        else:
            marca = "❌"
            losses += 1

        etapa = op.get("etapa_final") or 0

        selo = ""
        if final == "WIN" and etapa:
            selo = f" G{etapa}"
        if final == "WIN":
            por_etapa[min(int(etapa), 2)] = por_etapa.get(min(int(etapa), 2), 0) + 1

        hora = datetime.fromtimestamp(
            int(op["entrada_em"]), tz=FUSO_BR
        ).strftime("%H:%M")

        linhas.append(
            f"{hora}  {nome_bonito(op['par'])}  {marca}{selo}"
        )

    total = wins + losses

    if total == 0:
        return None

    taxa = (wins / total) * 100

    cortadas = 0
    if len(linhas) > RELATORIO_MAX_LINHAS:
        cortadas = len(linhas) - RELATORIO_MAX_LINHAS
        linhas = linhas[-RELATORIO_MAX_LINHAS:]

    dia = datetime.fromtimestamp(inicio, tz=FUSO_BR).strftime("%d/%m/%Y")
    h1 = datetime.fromtimestamp(inicio, tz=FUSO_BR).strftime("%H:%M")
    h2 = datetime.fromtimestamp(fim, tz=FUSO_BR).strftime("%H:%M")

    cabecalho = (
        f"📊 <b>Relatório da Sessão {nome}</b>\n"
        f"{dia} · {h1} às {h2}\n"
        "────────────\n"
    )

    if cortadas:
        cabecalho += (
            f"<i>(mostrando as {RELATORIO_MAX_LINHAS} últimas de "
            f"{total + cortadas})</i>\n"
        )

    corpo = "\n".join(linhas)

    # PONTO DE EMPATE — com pagamento de 86%:
    #   - SEM gale (só a entrada): 53,8%.
    #   - COM gale até o G2: cada LOSS custa a entrada + G1 + G2
    #     (1 + 2,16 + 4,68 = quase 8 entradas), e um WIN paga só
    #     0,86. O empate sobe para ~90%.
    # Antes a taxa COM gale era comparada com 53,8% e o relatório
    # dizia "acima do empate" com 80%, quando na verdade era perda.
    def _veredito(taxa_x, empate_x):
        return "acima do empate" if taxa_x >= empate_x else "ABAIXO do empate"

    taxa_entrada = (entrada_win / entrada_total * 100) if entrada_total else None

    linha_entrada = (
        f"🎯 Entrada (sem gale): {taxa_entrada:.1f}% — "
        f"{_veredito(taxa_entrada, 53.8)} (53,8%)\n"
        if taxa_entrada is not None else ""
    )

    rodape = (
        "\n────────────\n"
        f"✅ Wins: {wins}  (direto {por_etapa.get(0, 0)} · "
        f"G1 {por_etapa.get(1, 0)} · G2 {por_etapa.get(2, 0)})\n"
        f"❌ Losses: {losses}\n"
        f"{linha_entrada}"
        f"🔁 Com gale até G2: {taxa:.1f}% — {_veredito(taxa, 90.0)} (~90%)\n"
        f"📈 Total de operações: {total}\n"
        "\n<i>Com pagamento de 86%: sem gale o empate é 53,8%. "
        "Com gale até o G2, cada LOSS custa quase 8 entradas, por "
        "isso o empate com gale sobe para ~90%. Empate de vela não "
        "entra na conta.</i>"
    )

    return cabecalho + corpo + rodape


# ============================================================
# VIGIA — O ROBÔ SE CONSERTA SOZINHO
# ============================================================
#
# POR QUE A VERSÃO ANTERIOR NÃO BASTAVA
#
# Ela perguntava à biblioteca: "está conectado?" (check_connect).
# E a biblioteca da IQ Option às vezes MENTE: responde "sim" com
# a sessão já morta por dentro. O socket continua aberto, mas
# nenhuma vela chega. O vigia acreditava e não fazia nada.
#
# Em 20/09 o robô parou às 9:44 exatamente assim. Só voltou quando
# o produtor apertou "Testar login agora" — que não pergunta nada:
# derruba a sessão e conecta de novo, sempre.
#
# COMO FUNCIONA AGORA
#
# O vigia olha o TRABALHO, não a promessa. Toda vela recebida
# anota a hora em _ultima_vela_recebida. Se passar tempo demais
# sem nenhuma vela chegar, o robô está quebrado — não importa o
# que check_connect diga.
#
# Aí ele faz o mesmo que o botão "Testar login agora":
#
#   1. derruba a sessão (mesmo que ela se diga viva)
#   2. limpa cadeado, pool e threads travadas
#   3. apaga o castigo
#   4. tenta conectar NA HORA, sem esperar a próxima volta
#
# POR QUE DÁ PARA CONFIAR NA FALTA DE VELA
#
# O OTC roda 24 horas, e o robô busca velas a cada volta do
# worker (3 min). Fora do horário do Forex ele fica no OTC. Então
# em nenhum momento do dia é normal passar 10 minutos sem vela.
#
# O QUE ELE NÃO FAZ
#
# Não manda mensagem no grupo — o chat é dos alunos. Escreve só
# no log do Render.
#
# AJUSTES NO RENDER (opcional)
#
#   SAUDE_LIMITE   -> quanto tempo sem vela é problema (padrão 600 = 10 min)
#   VIGIA_SEGUNDOS -> intervalo mínimo entre dois consertos (padrão 600)

SAUDE_LIMITE = max(300, int(os.getenv("SAUDE_LIMITE", "600")))

VIGIA_SEGUNDOS = max(300, int(os.getenv("VIGIA_SEGUNDOS", "600")))

# Começa na hora em que o servidor sobe. Se começasse em zero,
# o vigia acharia que o robô está parado desde 1970 e agiria na
# primeira volta, antes de dar tempo de a primeira vela chegar.
_ultima_vela_recebida = time.time()

_vigia_ultima_acao = 0
_vigia_consertos = 0


def vigia_hora_em_hora():
    """Destrava o robô quando nenhuma vela chega há muito tempo.

    O nome ficou por compatibilidade com a chamada no loop do
    worker. Hoje ela confere a cada volta (3 minutos) e só age
    quando precisa.
    """

    global _vigia_ultima_acao, _vigia_consertos
    global _falhas_seguidas, _freio_ate

    agora = time.time()
    sem_vela = agora - _ultima_vela_recebida

    # Saudável: velas chegando.
    if sem_vela < SAUDE_LIMITE:
        return

    # Já consertou há pouco — dá tempo para o conserto fazer
    # efeito, em vez de martelar a corretora.
    if agora - _vigia_ultima_acao < VIGIA_SEGUNDOS:
        return

    _vigia_ultima_acao = agora
    _vigia_consertos += 1

    print(
        "VIGIA: nenhuma vela há", int(sem_vela // 60),
        "min — derrubando a sessão e reconectando.",
        "(conserto nº", str(_vigia_consertos) + ")"
    )

    # 1) Derruba a sessão, mesmo que ela diga estar viva.
    try:
        invalidar_conexao()
    except Exception:
        pass

    # 2) Limpa cadeado, pool e threads travadas.
    try:
        _limpeza_total("vigia: sem vela há " + str(int(sem_vela)) + "s")
    except Exception:
        pass

    # 3) Apaga o castigo.
    _falhas_seguidas = 0
    _freio_ate = 0

    # 4) Tenta conectar agora, igual ao botão "Testar login".
    try:
        conectar_com_timeout()
        print("VIGIA: reconectado com sucesso.")
    except Exception as erro:
        print("VIGIA: ainda sem conexão —", str(erro)[:120])


def enviar_relatorio_sessao():
    """Manda o relatório da sessão que acabou de fechar."""

    if not RELATORIO_SESSAO:
        return

    try:
        inicio, fim, nome, chave = _sessao_recem_fechada()
    except Exception:
        return

    # Dá tempo para os últimos sinais da sessão fecharem o gale.
    passou = time.time() - fim

    if passou < RELATORIO_ESPERA_SEG:
        return

    if (
        passou < RELATORIO_ESPERA_MAX_SEG
        and _pendentes_do_grupo_na_sessao(inicio, fim) > 0
    ):
        return

    operacoes = _buscar_operacoes_da_sessao(inicio, fim)

    texto = montar_relatorio_sessao(operacoes, nome, inicio, fim)

    # Sessão sem nenhuma operação fechada não gera mensagem. Melhor o
    # silêncio do que encher o grupo de relatório vazio de madrugada.
    #
    # A chave também NÃO é marcada nesse caso: se algum resultado
    # ainda estiver para ser conferido, a próxima volta do worker
    # pega e manda.
    if not texto:
        return

    # Marca ANTES de enviar. Se marcasse depois, uma falha do Telegram
    # no meio do caminho faria a próxima volta tentar de novo — e o
    # grupo poderia receber o mesmo relatório duas vezes.
    if not _marcar_relatorio_enviado(chave):
        return

    try:
        _executor_telegram.submit(_enviar_telegram_texto_sync, texto)
        print("RELATÓRIO: sessão", nome, "enviada ao grupo.")
    except Exception:
        pass


# ============================================================
# RESUMO DE CADA HORA (IMAGEM WIN x LOSS)
# ============================================================
#
# Em vez de mandar o resultado de cada sinal no grupo VIP, manda UMA
# imagem por hora:
#
#     RESULTADO DA HORA
#     06:00 até 07:00
#     WIN 60  x  10 LOSS
#
# Conta o robô e o MT4 juntos, só o que FOI AO GRUPO, com o gale já
# considerado (WIN no G1/G2 conta como WIN).
#
# O grupo grátis NÃO muda: continua com o resultado de cada sinal da
# lista e o resumo da lista.
#
# Hora sem nenhum resultado não manda nada.
#
# O resultado de cada sinal (sticker + texto) CONTINUA saindo normal;
# a imagem da hora vem a mais.
# Para desligar a imagem da hora: RESULTADO_POR_HORA=0 no Render.

RESULTADO_POR_HORA = os.getenv("RESULTADO_POR_HORA", "1") != "0"

# Espera depois que a hora fecha: o sinal das 06:58 ainda está no
# G1/G2 às 07:00. Espera 5 min; se ainda tiver sinal sem resultado,
# espera até 25 min. Passou disso, manda com o que tem.
RESUMO_HORA_ESPERA_SEG = 300
RESUMO_HORA_ESPERA_MAX_SEG = 1500

# Imagem da hora: sai TODA hora (hora do Brasil), 5 min depois da
# hora fechar, sempre que a hora teve resultado.
# E 2 TOTAIS por dia, 12h cada:
#   21:06 -> TOTAL de 09:00 até 21:00 (RESULTADO DO DIA)
#   09:06 -> TOTAL de 21:00 até 09:00 (RESULTADO DA NOITE)
# (RESUMO_HORA_INICIO e RESUMO_HORA_FIM valem só para os TOTAIS).
RESUMO_HORA_INICIO = int(os.getenv("RESUMO_HORA_INICIO", "9"))
RESUMO_HORA_FIM = int(os.getenv("RESUMO_HORA_FIM", "21"))


def _hora_recem_fechada(agora=None):
    """(inicio, fim, chave) da última hora cheia que já fechou."""

    agora = agora or datetime.now(tz=FUSO_BR)
    fim = agora.replace(minute=0, second=0, microsecond=0)
    inicio = fim - timedelta(hours=1)
    chave = "hora|" + inicio.strftime("%Y-%m-%d %H")
    return int(inicio.timestamp()), int(fim.timestamp()), chave


def _contar_resultados_hora(inicio, fim):
    """Soma robô + MT4 da janela. Devolve dict com win, loss,
    empate e pendentes (foram ao grupo e ainda sem resultado)."""

    # WIN_0 / WIN_1 / WIN_2 = WIN direto, no Gale 1, no Gale 2.
    conta = {"WIN": 0, "LOSS": 0, "EMPATE": 0, "pendentes": 0,
             "WIN_0": 0, "WIN_1": 0, "WIN_2": 0}

    if not _DB_PRONTO:
        return conta

    consultas = [
        # Robô Python
        (
            "SELECT resultado_final AS r, COALESCE(etapa_final, 0) AS e, COUNT(*) AS n "
            "  FROM historico_sinais "
            " WHERE entrada_em >= ? AND entrada_em < ? AND avisado_tg = 1 "
            "   AND resultado_final IN ('WIN', 'LOSS', 'EMPATE') "
            " GROUP BY resultado_final, COALESCE(etapa_final, 0)",
            "SELECT COUNT(*) AS n FROM historico_sinais "
            " WHERE entrada_em >= ? AND entrada_em < ? AND avisado_tg = 1 "
            "   AND resultado_final IS NULL AND resultado IS NULL",
        ),
        # MT4 (só o que foi ao grupo do robô)
        (
            "SELECT resultado_final AS r, COALESCE(etapa, 0) AS e, COUNT(*) AS n "
            "  FROM mt4_sinais "
            " WHERE entrada_em >= ? AND entrada_em < ? AND avisado = 1 "
            "   AND no_grupo_robo = 1 "
            "   AND resultado_final IN ('WIN', 'LOSS', 'EMPATE') "
            " GROUP BY resultado_final, COALESCE(etapa, 0)",
            "SELECT COUNT(*) AS n FROM mt4_sinais "
            " WHERE entrada_em >= ? AND entrada_em < ? AND avisado = 1 "
            "   AND no_grupo_robo = 1 AND resultado_final IS NULL",
        ),
    ]

    for sql_res, sql_pend in consultas:
        try:
            with _db_lock:
                conexao = _conectar_db()
                try:
                    for linha in conexao.execute(sql_res, (int(inicio), int(fim))).fetchall():
                        n = int(linha["n"] or 0)
                        conta[linha["r"]] += n
                        if linha["r"] == "WIN":
                            etapa = max(0, min(2, int(linha["e"] or 0)))
                            conta["WIN_" + str(etapa)] += n
                    p = conexao.execute(sql_pend, (int(inicio), int(fim))).fetchone()
                    conta["pendentes"] += int(p["n"] or 0) if p else 0
                finally:
                    conexao.close()
        except Exception as erro:
            print("RESUMO HORA: erro ao contar —", str(erro)[:120])

    return conta


def _fonte_resumo(tamanho):
    """Fonte com acento. Tenta a DejaVu do servidor; senão a do Pillow."""

    from PIL import ImageFont

    for caminho in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
        "DejaVuSans-Bold.ttf",
    ):
        try:
            return ImageFont.truetype(caminho, tamanho)
        except Exception:
            pass
    try:
        return ImageFont.load_default(size=tamanho)
    except Exception:
        return ImageFont.load_default()


def _desenhar_resumo_hora(texto_hora, win, loss, empate, w0=0, w1=0, w2=0,
                          titulo="RESULTADO DA HORA"):
    """PNG em memória (BytesIO) ou None se o Pillow não estiver instalado."""

    try:
        from io import BytesIO
        from PIL import Image, ImageDraw, ImageFilter
    except Exception:
        return None

    try:
        L, A = 1000, 700
        img = Image.new("RGBA", (L, A), (0, 0, 0, 255))
        d = ImageDraw.Draw(img)

        def gradiente(w, h, c1, c2):
            """Degradê de cima (c1) para baixo (c2)."""
            g = Image.new("RGBA", (w, h))
            gd = ImageDraw.Draw(g)
            for y in range(h):
                t = y / max(1, h - 1)
                gd.line([(0, y), (w, y)], fill=tuple(int(c1[k] + (c2[k] - c1[k]) * t) for k in range(3)) + (255,))
            return g

        def sombra(caixa, raio, desloc=(6, 14), forca=170, borrao=12):
            """Sombra borrada embaixo da caixa: dá o efeito de 'saltar'."""
            s = Image.new("RGBA", (L, A), (0, 0, 0, 0))
            x0, y0, x1, y1 = caixa
            ImageDraw.Draw(s).rounded_rectangle(
                (x0 + desloc[0], y0 + desloc[1], x1 + desloc[0], y1 + desloc[1]),
                radius=raio, fill=(0, 0, 0, forca))
            img.alpha_composite(s.filter(ImageFilter.GaussianBlur(borrao)))

        def caixa3d(caixa, raio, c1, c2, borda, brilho=40, com_sombra=True):
            """Caixa com sombra, degradê, brilho em cima e borda clara."""
            x0, y0, x1, y1 = caixa
            w, h = x1 - x0, y1 - y0
            if com_sombra:
                sombra(caixa, raio)
            mascara = Image.new("L", (w, h), 0)
            ImageDraw.Draw(mascara).rounded_rectangle((0, 0, w - 1, h - 1), radius=raio, fill=255)
            img.paste(gradiente(w, h, c1, c2), (x0, y0), mascara)
            # brilho de vidro na metade de cima
            vidro = Image.new("RGBA", (w, h), (0, 0, 0, 0))
            ImageDraw.Draw(vidro).rounded_rectangle(
                (5, 5, w - 6, h // 2), radius=max(4, raio - 5), fill=(255, 255, 255, brilho))
            img.alpha_composite(vidro, (x0, y0))
            d.rounded_rectangle(caixa, radius=raio, outline=borda, width=4)

        def texto3d(texto, y, fonte, cor, cor_lado, prof=5, x0=0, x1=L):
            """Texto com 'espessura': várias cópias escuras deslocadas
            embaixo + uma sombra preta, e o texto claro por cima."""
            caixa = d.textbbox((0, 0), texto, font=fonte)
            x = x0 + (x1 - x0 - (caixa[2] - caixa[0])) / 2 - caixa[0]
            d.text((x + prof + 3, y + prof + 4), texto, font=fonte, fill=(4, 5, 14, 255))
            for i in range(prof, 0, -1):
                d.text((x + i, y + i), texto, font=fonte, fill=cor_lado)
            d.text((x, y), texto, font=fonte, fill=cor)

        # fundo em degradê + moldura
        img.paste(gradiente(L, A, (24, 32, 72), (5, 7, 18)), (0, 0))
        d.rounded_rectangle((14, 14, L - 14, A - 14), radius=30, outline=(70, 95, 170), width=3)

        # faixa de cima em 3D
        caixa3d((24, 22, L - 24, 128), 26, (52, 70, 140), (20, 28, 64), (95, 125, 210), brilho=30)

        # logotipo DW nos dois cantos da faixa (arquivo logo_dw.png,
        # junto do app.py). Sem o arquivo, a imagem sai sem logo.
        try:
            caminho_logo = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logo_dw.png")
            if os.path.isfile(caminho_logo):
                logo = Image.open(caminho_logo).convert("RGBA").resize((92, 92), Image.LANCZOS)
                for lx in (40, L - 40 - 92):
                    sombra((lx, 29, lx + 92, 121), 46, desloc=(3, 6), forca=200, borrao=6)
                    img.alpha_composite(logo, (lx, 29))
        except Exception as erro:
            print("RESUMO HORA: logo não carregou —", str(erro)[:80])

        texto3d(titulo, 44, _fonte_resumo(46), (255, 210, 70), (150, 95, 0), prof=4)
        texto3d(texto_hora, 150, _fonte_resumo(58), (255, 255, 255), (80, 95, 150), prof=5)

        # caixas WIN e LOSS em 3D
        f_rot = _fonte_resumo(44)
        f_num = _fonte_resumo(120)
        caixas = (
            ((70, 250, 440, 480), (0, 205, 105), (0, 110, 55), (120, 255, 170), (0, 70, 35), "WIN", win),
            ((560, 250, 930, 480), (235, 60, 85), (120, 15, 35), (255, 140, 155), (80, 10, 25), "LOSS", loss),
        )
        for caixa, c1, c2, borda, lado, rot, num in caixas:
            caixa3d(caixa, 26, c1, c2, borda)
            x0, y0, x1, _ = caixa
            texto3d(rot, y0 + 20, f_rot, (255, 255, 255), lado, prof=3, x0=x0, x1=x1)
            texto3d(str(num), y0 + 80, f_num, (255, 255, 255), lado, prof=7, x0=x0, x1=x1)

        texto3d("x", 310, _fonte_resumo(80), (215, 225, 255), (60, 70, 120), prof=4)

        # rodapé: % e empates
        total = win + loss
        pct = round(100.0 * win / total) if total else 0
        rodape = f"Acerto: {pct}%"
        if empate:
            rodape += f"   ·   Empate: {empate}"
        texto3d(rodape, 505, _fonte_resumo(40), (235, 240, 255), (60, 70, 120), prof=3)

        # de onde vieram os WIN: direto, Gale 1, Gale 2
        # cada um na sua cor: Direto verde, G1 amarelo, G2 laranja
        f_gale = _fonte_resumo(40)
        partes = (
            (f"Direto: {w0}", (120, 255, 170), (0, 70, 35),   90, 390),
            (f"G1: {w1}",     (255, 225, 60),  (120, 90, 0),  390, 640),
            (f"G2: {w2}",     (255, 150, 40),  (130, 55, 0),  640, 910),
        )
        for txt, cor, lado, gx0, gx1 in partes:
            texto3d(txt, 562, f_gale, cor, lado, prof=3, x0=gx0, x1=gx1)
        for sx in (390, 640):
            texto3d("·", 562, f_gale, (150, 160, 200), (40, 45, 80), prof=2, x0=sx - 20, x1=sx + 20)

        texto3d("DEAF WISDOM ACADEMY", 628, _fonte_resumo(34), (70, 175, 255), (10, 60, 150), prof=3)

        img = img.convert("RGB")
        saida = BytesIO()
        img.save(saida, format="PNG")
        saida.name = "resultado_hora.png"
        saida.seek(0)
        return saida

    except Exception as erro:
        print("RESUMO HORA: erro ao desenhar —", str(erro)[:120])
        return None


def _enviar_resumo_hora_sync(png, legenda):
    """Manda a imagem; se não houver imagem, manda só o texto."""

    if png is not None:
        estado, _ = _post_telegram(
            "sendPhoto",
            data={"chat_id": TELEGRAM_CHAT_ID, "caption": legenda, "parse_mode": "HTML"},
            files={"photo": png},
        )
        if estado != FALHOU:
            return estado
        print("RESUMO HORA: imagem não foi — mandando em texto.")

    return _enviar_telegram_texto_sync(legenda)


def enviar_resumo_hora():
    """Chamado a cada volta do worker. Sai UMA vez por hora (chave no banco)."""

    if not RESULTADO_POR_HORA:
        return

    try:
        inicio, fim, chave = _hora_recem_fechada()
    except Exception:
        return

    # Imagem da hora: TODAS as horas do dia (22h, 23h, 0h... também).
    # Hora sem nenhum resultado não manda nada (ver abaixo).
    # O TOTAL do dia continua de 09:00 até 21:00 (sai 21:06).

    passou = time.time() - fim
    if passou < RESUMO_HORA_ESPERA_SEG:
        return

    conta = _contar_resultados_hora(inicio, fim)

    if passou < RESUMO_HORA_ESPERA_MAX_SEG and conta["pendentes"] > 0:
        return

    win, loss, empate = conta["WIN"], conta["LOSS"], conta["EMPATE"]

    # Hora sem resultado: silêncio (e a chave NÃO é marcada).
    if win + loss + empate == 0:
        return

    if not _marcar_relatorio_enviado(chave):
        return

    h0 = datetime.fromtimestamp(inicio, tz=FUSO_BR).strftime("%H:%M")
    h1 = datetime.fromtimestamp(fim, tz=FUSO_BR).strftime("%H:%M")
    texto_hora = f"{h0} até {h1}"

    legenda = (
        f"📊 <b>RESULTADO {texto_hora}</b>\n"
        f"✅ WIN <b>{win}</b>  x  <b>{loss}</b> LOSS ❌\n"
        f"🟢 Direto {conta['WIN_0']}  🟡 G1 {conta['WIN_1']}  🟠 G2 {conta['WIN_2']}"
        + (f"\n🤝 Empate: {empate}" if empate else "")
    )

    png = _desenhar_resumo_hora(texto_hora, win, loss, empate,
                                conta["WIN_0"], conta["WIN_1"], conta["WIN_2"])

    try:
        _executor_telegram.submit(_enviar_resumo_hora_sync, png, legenda)
        print("RESUMO HORA:", texto_hora, "WIN", win, "x", loss, "LOSS",
              "(imagem)" if png is not None else "(texto)")
    except Exception:
        pass


def enviar_resumo_dia():
    """Dois TOTAIS por dia, 12h cada (chave no banco, sai 1 vez só):
      - DIA:   09:00 até 21:00, sai às 21:06
      - NOITE: 21:00 até 09:00 (do dia seguinte), sai às 09:06
    Cada um sai depois da imagem da última hora dele."""

    _enviar_total_periodo(RESUMO_HORA_INICIO, RESUMO_HORA_FIM,
                          "total", "RESULTADO DO DIA")
    _enviar_total_periodo(RESUMO_HORA_FIM, RESUMO_HORA_INICIO,
                          "noite", "RESULTADO DA NOITE")


def _enviar_total_periodo(hora_ini, hora_fim, prefixo, titulo):
    """TOTAL de hora_ini até hora_fim (hora do Brasil).
    Se hora_fim for menor que hora_ini, o período passa da meia-noite
    (ex.: 21h até 9h)."""

    if not RESULTADO_POR_HORA:
        return

    agora = datetime.now(tz=FUSO_BR)
    fim_dt = agora.replace(hour=hora_fim % 24, minute=0, second=0, microsecond=0)
    if agora < fim_dt:
        return                      # ainda não deu a hora do fim hoje
    horas = (hora_fim - hora_ini) % 24 or 24
    ini_dt = fim_dt - timedelta(hours=horas)
    inicio, fim = int(ini_dt.timestamp()), int(fim_dt.timestamp())
    chave = prefixo + "|" + ini_dt.strftime("%Y-%m-%d")

    passou = time.time() - fim
    if passou < RESUMO_HORA_ESPERA_SEG + 60:    # um pouco depois da imagem da hora
        return
    if passou > 6 * 3600:                       # passou muito (servidor ficou fora): não manda velho
        return

    conta = _contar_resultados_hora(inicio, fim)
    if passou < RESUMO_HORA_ESPERA_MAX_SEG + 60 and conta["pendentes"] > 0:
        return

    win, loss, empate = conta["WIN"], conta["LOSS"], conta["EMPATE"]
    if win + loss + empate == 0:
        return

    if not _marcar_relatorio_enviado(chave):
        return

    texto_hora = f"{ini_dt.strftime('%H:%M')} até {fim_dt.strftime('%H:%M')}"
    legenda = (
        f"{'🌙' if prefixo == 'noite' else '🏆'} <b>{titulo} {texto_hora}</b>\n"
        f"✅ WIN <b>{win}</b>  x  <b>{loss}</b> LOSS ❌\n"
        f"🟢 Direto {conta['WIN_0']}  🟡 G1 {conta['WIN_1']}  🟠 G2 {conta['WIN_2']}"
        + (f"\n🤝 Empate: {empate}" if empate else "")
    )
    png = _desenhar_resumo_hora(texto_hora, win, loss, empate,
                                conta["WIN_0"], conta["WIN_1"], conta["WIN_2"],
                                titulo=titulo)
    try:
        _executor_telegram.submit(_enviar_resumo_hora_sync, png, legenda)
        print("RESUMO " + ("NOITE" if prefixo == "noite" else "DIA") + ":",
              texto_hora, "WIN", win, "x", loss, "LOSS")
    except Exception:
        pass


# ============================================================
# LIMPEZA DIÁRIA DO BANCO
# ============================================================
#
# Roda uma vez por dia, sozinha. Faz três coisas:
#
# 1. APAGA PENDENTES MORTOS
#    Sinal com resultado em branco que já passou da hora de ser
#    conferido. A vela dele saiu do histórico da corretora, então
#    ele nunca mais fecha.
#
#    Isso não é só sujeira: o worker busca os pendentes com
#    "ORDER BY entrada_em ASC LIMIT 20", ou seja, os MAIS ANTIGOS
#    primeiro. Vinte mortos na frente da fila e nenhum sinal novo
#    chega a ser conferido. A limpeza destrava isso.
#
# 2. APAGA HISTÓRICO VELHO
#    O aprendizado usa as últimas 200 operações de cada combinação
#    (JANELA_HISTORICO). Guardar mais de 90 dias não muda decisão
#    nenhuma — só ocupa disco.
#
# 3. DEVOLVE O ESPAÇO (VACUUM)
#    O SQLite não encolhe o arquivo sozinho depois de apagar. Sem
#    o VACUUM o disco continua ocupado pelo que já foi excluído.
#
# Para desligar: LIMPEZA_DIARIA=0 no Render.

LIMPEZA_DIARIA = os.getenv("LIMPEZA_DIARIA", "1") != "0"

# Dias de histórico guardados. Abaixo de 30 o aprendizado começa a
# perder amostra; por isso o piso.
LIMPEZA_DIAS_HISTORICO = max(
    30,
    int(os.getenv("LIMPEZA_DIAS_HISTORICO", "90"))
)

# Depois de quantas horas um pendente é dado como perdido.
#
# Seis horas é bem além de qualquer chance: a conferência busca no
# máximo 100 velas de 1 minuto, ou seja, alcança cerca de 100
# minutos para trás. Passando disso, a vela não existe mais para
# consultar.
LIMPEZA_HORAS_PENDENTE = max(
    2,
    int(os.getenv("LIMPEZA_HORAS_PENDENTE", "6"))
)


def _marcar_manutencao(chave):
    """True só na primeira vez do dia."""

    if not _DB_PRONTO:
        return False

    try:
        with _db_lock:
            conexao = _conectar_db()
            cursor = conexao.execute(
                "INSERT OR IGNORE INTO manutencao_feita "
                "(chave, feita_em) VALUES (?, ?)",
                (str(chave), int(time.time())),
            )
            conexao.commit()
            novo = cursor.rowcount > 0
            conexao.close()
        return novo
    except Exception:
        return False


def limpar_banco():
    """Limpeza diária. Nunca levanta exceção."""

    if not LIMPEZA_DIARIA or not _DB_PRONTO:
        return

    try:
        hoje = datetime.now(tz=FUSO_BR).date().isoformat()
    except Exception:
        return

    if not _marcar_manutencao("limpeza|" + hoje):
        return

    agora = int(time.time())
    corte_pendente = agora - (LIMPEZA_HORAS_PENDENTE * 3600)
    corte_historico = agora - (LIMPEZA_DIAS_HISTORICO * 86400)

    pendentes = 0
    antigos = 0
    relatorios = 0

    try:
        with _db_lock:
            conexao = _conectar_db()

            # 1) Pendentes que nunca vão fechar.
            cur = conexao.execute(
                """
                DELETE FROM historico_sinais
                 WHERE resultado IS NULL
                   AND entrada_em < ?
                """,
                (corte_pendente,),
            )
            pendentes = cur.rowcount

            # 2) Histórico além da janela guardada.
            cur = conexao.execute(
                "DELETE FROM historico_sinais WHERE entrada_em < ?",
                (corte_historico,),
            )
            antigos = cur.rowcount

            # 3) Controle de relatórios antigos. Serve só para não
            #    repetir envio; passado um mês, não tem utilidade.
            cur = conexao.execute(
                "DELETE FROM relatorios_enviados WHERE enviado_em < ?",
                (agora - (60 * 86400),),
            )
            relatorios = cur.rowcount

            # 4) Marcas de limpeza de meses atrás.
            conexao.execute(
                "DELETE FROM manutencao_feita WHERE feita_em < ?",
                (agora - (60 * 86400),),
            )

            conexao.commit()
            conexao.close()

    except Exception as erro:
        print("LIMPEZA: falhou —", str(erro)[:120])
        return

    # O VACUUM vai FORA da transação: o SQLite recusa rodar ele
    # dentro de uma, e num banco grande pode demorar alguns
    # segundos. Por isso também fica no seu próprio try — falhar
    # aqui não desfaz nada do que já foi apagado.
    try:
        with _db_lock:
            conexao = _conectar_db()
            conexao.isolation_level = None
            conexao.execute("VACUUM")
            conexao.close()
    except Exception:
        pass

    print(
        "LIMPEZA:", hoje,
        "— pendentes mortos:", pendentes,
        "| histórico velho:", antigos,
        "| relatórios:", relatorios,
    )


def _loop_worker(geracao=0):
    """Loop único: primeiro fecha resultados, depois procura sinais."""
    global _WORKER_ATIVO, _WORKER_GERACAO

    with _WORKER_LOCK:
        if _WORKER_ATIVO and geracao <= _WORKER_GERACAO:
            return
        _WORKER_ATIVO = True
        _WORKER_GERACAO = geracao

    # Esta thread sabe de qual geração ela é (ver
    # _worker_da_geracao_atual): se travar e um worker novo assumir,
    # ela não manda mais nada para o grupo.
    _contexto_tg.geracao = geracao

    while True:

        # Um worker mais novo assumiu (este tinha travado): sai.
        if geracao != _WORKER_GERACAO:
            return

        # Batida do coração: prova que o robô está vivo.
        # O /diagnostico compara com a hora atual — passou de
        # 6 minutos sem batida, a thread morreu.
        globals()["_worker_ultima_volta"] = int(time.time())

        try:
            # ------------------------------------------------------
            # CONEXÃO ANTES DE QUALQUER ALUNO PEDIR
            # ------------------------------------------------------
            # A primeira conexão é a lenta. Se ela acontecer só quando
            # um aluno abre o painel, é ELE quem espera os 20 segundos
            # — e muitas vezes leva o erro de tempo esgotado.
            #
            # O worker sobe junto com o servidor, então fazemos a
            # primeira conexão aqui, antes de qualquer visita. Quando o
            # aluno chegar, a sessão já está pronta e a resposta é
            # imediata.
            #
            # Falhar aqui não é problema: a rota tenta de novo por
            # conta própria.
            try:
                conectar_com_timeout()
            except Exception as erro:
                print("WORKER: conexão IQ Option falhou —", type(erro).__name__, str(erro)[:200])

            _processar_resultados_worker()
            _processar_sinais_worker()
        except Exception as erro:
            print("WORKER: erro no ciclo —", type(erro).__name__, str(erro)[:250])

        # O relatório é tentado a cada volta, mas só sai UMA vez por
        # sessão — quem garante isso é a chave gravada no banco.
        #
        # Tentar sempre é de propósito: se o servidor estiver fora do
        # ar às 18:00, o relatório da TARDE sai assim que ele voltar,
        # em vez de se perder.
        #
        # Fica fora do try acima para que uma falha na busca de sinais
        # não impeça o relatório de ser enviado.
        try:
            enviar_relatorio_sessao()
        except Exception:
            pass

        # Imagem WIN x LOSS da hora que fechou (1 vez por hora).
        try:
            enviar_resumo_hora()
        except Exception as erro:
            print("RESUMO HORA: erro —", str(erro)[:120])

        # Imagens com o TOTAL: dia 09:00–21:00 (sai 21:06) e
        # noite 21:00–09:00 (sai 09:06).
        try:
            enviar_resumo_dia()
        except Exception as erro:
            print("RESUMO DIA: erro —", str(erro)[:120])

        # Aviso animado na hora de cada lista do grupo grátis.
        try:
            gratis_aviso_inicio()
        except Exception:
            pass

        # Fecha as listas do grupo grátis que já terminaram.
        try:
            gratis_fechar_listas()
        except Exception:
            pass

        # Vigia: roda a cada volta, mas só age de hora em hora.
        try:
            vigia_hora_em_hora()
        except Exception:
            pass

        # Limpeza automática do cache de velas (a cada volta).
        try:
            limpar_cache_velas()
        except Exception:
            pass

        # Limpeza do banco. Tentada a cada volta, acontece uma vez
        # por dia — a marca no banco é quem segura.
        #
        # Depois do relatório de propósito: se um dia der ruim, o
        # grupo já recebeu a mensagem antes de qualquer exclusão.
        try:
            limpar_banco()
        except Exception:
            pass

        # ------------------------------------------------
        # UMA VOLTA A CADA 3 MINUTOS
        # ------------------------------------------------
        # A conexão com a corretora é UMA só, dividida entre
        # este worker e o painel do site. Rodando a cada 5
        # segundos, o worker ficava com ela quase o tempo
        # todo e o painel devolvia 503 e 502 ao aluno.
        #
        # 3 minutos combina com o resto do sistema:
        #   - o intervalo entre sinais no grupo também é 3 min;
        #   - a sequência de gale leva 3 min para fechar.
        #
        # Buscar mais que isso não adianta: o sinal não sairia
        # de qualquer jeito, e ainda gastaria conexão e
        # recursos do Render à toa.
        #
        # Acorda logo depois da virada do minuto, quando a
        # vela acabou de fechar — assim a leitura é sempre de
        # vela fechada, nunca de vela pela metade.
        INTERVALO_WORKER = int(
            os.getenv("INTERVALO_WORKER", "180")
        )

        # ACORDA SÓ QUANDO A VELA ESTÁ COMPLETA
        #
        # Antes acordava 2 s depois da virada. Só que a vela que
        # acabou de fechar pode vir da corretora com o fechamento
        # ainda incompleto nos primeiros segundos (é o motivo do
        # FOLGA_FECHAMENTO = 3 no resultado). O sinal nascia dessa
        # vela pela metade.
        #
        # Agora espera a mesma folga do resultado, mais 2 s de
        # margem (padrão 5 s). A entrada continua com ~55 s de
        # aviso no grupo.
        agora = time.time()
        proxima = (
            (int(agora // INTERVALO_WORKER) + 1)
            * INTERVALO_WORKER
        ) + FOLGA_FECHAMENTO + 2
        espera = proxima - agora
        time.sleep(espera if espera > 0 else INTERVALO_WORKER)


def iniciar_worker_automatico():
    """Sobe o worker — só no processo DONO, e só uma vez.

    Também recupera a thread se ela tiver morrido: com
    --preload as threads criadas antes da divisão em workers
    morrem no fork, sem deixar erro nenhum no log.
    """

    def _worker_saudavel():
        vivas = {
            t.name for t in threading.enumerate() if t.is_alive()
        }
        tem = any(n.startswith("dw-academy-worker") for n in vivas)
        if not tem:
            return False
        # Vivo, mas TRAVADO? A batida do coração acontece a cada
        # volta (3 min). Sem batida há muito tempo = travado.
        limite = int(os.getenv("INTERVALO_WORKER", "180")) * 2 + 180
        ultima = globals().get("_worker_ultima_volta", 0) or 0
        if ultima and time.time() - ultima > limite:
            return False
        return True

    if _worker_saudavel():
        _iniciar_manter_acordado()
        _iniciar_acompanhante()
        return

    with _WORKER_LOCK:

        # Confere de novo dentro do lock: outra requisição
        # pode ter subido a thread no meio do caminho.
        if _worker_saudavel():
            return

        if not sou_o_dono_do_worker():
            return

        try:
            nova = _WORKER_GERACAO + 1
            # A batida é renovada já, para a próxima visita não
            # achar que o worker novo também travou.
            globals()["_worker_ultima_volta"] = int(time.time())
            thread = threading.Thread(
                target=_loop_worker,
                args=(nova,),
                name="dw-academy-worker-" + str(nova),
                daemon=True,
            )
            thread.start()
            print("WORKER: iniciado, pid", os.getpid(), "geracao", nova)
        except Exception:
            pass

    _iniciar_manter_acordado()
    _iniciar_acompanhante()


# ============================================================
# ACOMPANHANTE — O RESULTADO SAI NA HORA CERTA
# ============================================================
#
# O worker só roda de 3 em 3 minutos. O resultado de um sinal
# do grupo dependia dessa volta (ou de um aluno com o painel
# aberto). De madrugada, sem aluno, o LOSS ou o WIN 2G chegava
# até 3 minutos atrasado — às vezes DEPOIS do sinal seguinte.
#
# Este acompanhante olha SÓ a operação aberta no grupo, a cada
# 5 segundos, e confere assim que cada vela fecha:
#
#   vela de entrada fecha -> WIN?          manda já
#   vela do G1 fecha      -> WIN 1G?       manda já
#   vela do G2 fecha      -> WIN 2G / LOSS manda já
#
# É uma consulta pequena por vela (a memória de velas costuma
# responder sem nem ir à corretora). A conferência é a MESMA do
# resto do robô (resultado_sinal), e o banco garante que cada
# resultado sai uma vez só.

ACOMPANHANTE_INTERVALO = max(2, int(os.getenv("ACOMPANHANTE_INTERVALO", "5")))


def _acompanhar_sequencia():
    """Confere a operação aberta no grupo, se uma vela nova fechou."""

    with _lock_espera_entrada:
        aberta = dict(_sequencia_aberta) if _sequencia_aberta else None

    if not aberta or aberta.get("sinal") not in ("CALL", "PUT"):
        return

    # Operação do MT4: quem fecha é o EA, mandando o resultado.
    if aberta.get("origem", "robo") != "robo":
        return

    par = aberta["par"]
    entrada = int(aberta["entrada_em"])
    sinal = aberta["sinal"]

    # Quantas velas da operação já fecharam (com folga): 0 a 3.
    fechadas = int(
        (time.time() - FOLGA_FECHAMENTO - entrada) // TIMEFRAME
    )
    fechadas = max(0, min(3, fechadas))

    if fechadas < 1 or fechadas <= int(aberta.get("conferidas") or 0):
        return

    caminho = f"/resultado/{par}?inicio={entrada}&sinal={sinal}"

    with app.test_request_context(caminho):
        resposta = resultado_sinal(par)

    dados = _ler_json_resposta(resposta) or {}

    # Só marca como conferida se a conferência rodou de verdade.
    # Falha de conexão ou vela ainda sem dado: tenta de novo daqui
    # a 5 segundos.
    if "m1" not in dados or dados.get("m1") is None:
        return

    # QUANTAS ETAPAS FORAM CONFERIDAS DE VERDADE
    # Antes marcava todas as velas fechadas como conferidas assim
    # que a vela de ENTRADA era lida — mesmo quando a vela do G1
    # (ou do G2) ainda não tinha chegado. Aí o acompanhante parava
    # de olhar, e o WIN 1G / LOSS só saía na volta seguinte do
    # robô: até 3 minutos atrasado, junto com o sinal novo.
    m1 = dados.get("m1")
    g1 = dados.get("g1")
    g2 = dados.get("g2")
    if m1 != "LOSS":
        prontas = 3                     # WIN ou EMPATE na entrada: acabou
    elif g1 is None:
        prontas = 1
    elif g1 != "LOSS":
        prontas = 3                     # G1 ganhou (ou empatou): acabou
    elif g2 is None:
        prontas = 2
    else:
        prontas = 3

    with _lock_espera_entrada:
        atual = _sequencia_aberta
        if (
            atual
            and atual.get("par") == par
            and int(atual.get("entrada_em") or 0) == entrada
        ):
            atual["conferidas"] = min(fechadas, prontas)


def _loop_acompanhante():
    print("ACOMPANHANTE: conferindo a operação do grupo a cada",
          ACOMPANHANTE_INTERVALO, "s")
    while True:
        time.sleep(ACOMPANHANTE_INTERVALO)
        try:
            _acompanhar_sequencia()
        except Exception as erro:
            print("ACOMPANHANTE: erro —", str(erro)[:120])


def _iniciar_acompanhante():
    try:
        vivas = {t.name for t in threading.enumerate() if t.is_alive()}
        if "dw-acompanhante" in vivas:
            return
        if not sou_o_dono_do_worker():
            return
        threading.Thread(
            target=_loop_acompanhante,
            name="dw-acompanhante",
            daemon=True,
        ).start()
    except Exception:
        pass


# ============================================================
# MANTER ACORDADO (o Telegram não para mais)
# ============================================================
# No Render, o serviço DORME quando fica um tempo sem visita.
# Dormindo, o worker para e o Telegram fica mudo — até alguém
# abrir uma página (ex.: /diagnostico), que acorda tudo de novo.
#
# Este vigia visita o PRÓPRIO endereço do robô a cada 10 minutos.
# Como o serviço nunca fica sem visita, ele não dorme mais.
# O Render já informa o endereço em RENDER_EXTERNAL_URL.
# (Se quiser outro endereço, crie a variável URL_PUBLICA.)
# Para desligar: crie MANTER_ACORDADO=0 nas variáveis do Render.
def _loop_manter_acordado():
    url = (os.getenv("URL_PUBLICA") or os.getenv("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
    if not url:
        print("ACORDADO: sem RENDER_EXTERNAL_URL/URL_PUBLICA — vigia desligado")
        return
    intervalo = max(60, int(os.getenv("INTERVALO_ACORDADO", "600")))
    print("ACORDADO: visitando", url + "/health", "a cada", intervalo, "s")
    while True:
        time.sleep(intervalo)
        try:
            requests.get(url + "/health", timeout=20)
        except Exception:
            pass


def _iniciar_manter_acordado():
    if os.getenv("MANTER_ACORDADO", "1") == "0":
        return
    try:
        vivas = {t.name for t in threading.enumerate() if t.is_alive()}
        if "dw-manter-acordado" in vivas:
            return
        if not sou_o_dono_do_worker():
            return
        threading.Thread(
            target=_loop_manter_acordado,
            name="dw-manter-acordado",
            daemon=True,
        ).start()
    except Exception:
        pass


@app.before_request
def _garantir_worker():
    """Sobe o worker na primeira visita ao serviço.

    POR QUE NÃO NO CARREGAMENTO DO MÓDULO:
    com o gunicorn em --preload, o código de carregamento roda
    no processo PAI, antes da divisão em workers. Duas coisas
    dão errado ao mesmo tempo:

      1. A thread morre no fork e o robô fica mudo;
      2. O PAI fica segurando a trava para sempre, e nenhum
         worker consegue assumir.

    Aqui isto roda sempre dentro de um worker de verdade, a
    trava é disputada de forma limpa e apenas um vence.
    """
    try:
        iniciar_worker_automatico()
    except Exception:
        pass


# ============================================================
# DIAGNÓSTICO — UMA PÁGINA COM O ESTADO DE TUDO
# ============================================================
#
# COMO INSTALAR
#
#   1. Cole TODO este arquivo no FINAL do app.py, depois da
#      rota /candles e antes do bloco "if __name__".
#
#   2. Faça as três edições pequenas descritas abaixo. Sem
#      elas a página funciona, mas os campos "último erro" e
#      "última volta do robô" ficam vazios.
#
#   3. Abra no navegador:
#
#        /diagnostico          -> só olha, não mexe em nada
#        /diagnostico?testar=1 -> apaga o freio e tenta logar
#                                 na IQ Option na hora
#        /diagnostico?json=1   -> os mesmos dados em JSON
#
# ------------------------------------------------------------
# EDIÇÃO 1 — guardar o motivo da falha
# ------------------------------------------------------------
# Hoje o motivo que a corretora dá é jogado fora. Troque a
# primeira linha de _registrar_falha_conexao por estas quatro:
#
#   def _registrar_falha_conexao(motivo=None):
#       """Conta a falha e liga o freio quando passa do limite."""
#
#       global _falhas_seguidas, _freio_ate
#       global _ultimo_erro_conexao, _ultimo_erro_em
#
#       if motivo:
#           _ultimo_erro_conexao = str(motivo)[:300]
#           _ultimo_erro_em = int(time.time())
#
#       _falhas_seguidas += 1
#       ...  (o resto continua igual)
#
# ------------------------------------------------------------
# EDIÇÃO 2 — passar o motivo, em conectar_com_timeout
# ------------------------------------------------------------
# Dois lugares, os dois dentro de conectar_com_timeout:
#
#   except concurrent.futures.TimeoutError:
#
#       _registrar_falha_conexao(
#           "Tempo esgotado: a corretora não respondeu em "
#           + str(timeout_segundos) + "s."
#       )
#       invalidar_conexao()
#       ...
#
#   except Exception as erro:          <- era "except Exception:"
#
#       _registrar_falha_conexao(str(erro))
#       raise
#
# ------------------------------------------------------------
# EDIÇÃO 3 — batida do coração do robô
# ------------------------------------------------------------
# Dentro de _loop_worker, logo depois do "while True:", uma
# linha só:
#
#   while True:
#       globals()["_worker_ultima_volta"] = int(time.time())
#       try:
#           ...
#
# Serve para saber se o robô está vivo. Ele deve dar uma volta
# a cada 3 minutos; se a última foi há mais que isso, a thread
# morreu.
# ============================================================


_APP_INICIADO_EM = int(time.time())

# Preenchidos pelas edições 1 e 3. Ficam assim se você não as
# fizer — a página avisa em vez de mentir.
_ultimo_erro_conexao = None
_ultimo_erro_em = 0
_worker_ultima_volta = 0


def _g(nome, padrao=None):
    """Lê uma variável global sem quebrar se ela não existir.

    A página de diagnóstico nunca pode ser a causa de um erro
    novo. Se algum dia uma variável mudar de nome, o campo
    aparece vazio e o resto continua funcionando.
    """
    return globals().get(nome, padrao)


def _tempo_curto(segundos):
    """Segundos viram '3 min 20 s', '2 h 5 min', '4 dias'."""

    try:
        segundos = int(segundos)
    except (TypeError, ValueError):
        return "--"

    if segundos < 0:
        return "--"

    if segundos < 60:
        return str(segundos) + " s"

    if segundos < 3600:
        return str(segundos // 60) + " min " + str(segundos % 60) + " s"

    if segundos < 86400:
        return str(segundos // 3600) + " h " + str((segundos % 3600) // 60) + " min"

    return str(segundos // 86400) + " dias"


def _hora_br(timestamp):
    if not timestamp:
        return "--"
    try:
        return datetime.fromtimestamp(
            int(timestamp), tz=FUSO_BR
        ).strftime("%d/%m %H:%M:%S")
    except Exception:
        return "--"


def _email_mascarado():
    """Mostra o começo do e-mail, o suficiente para conferir se
    é a conta certa, sem expor a conta inteira numa página que
    qualquer um pode abrir.
    """

    email = os.getenv("IQ_EMAIL") or ""

    if not email:
        return "não configurado"

    if "@" in email:
        nome, dominio = email.split("@", 1)
        return nome[:2] + "***@" + dominio

    return email[:2] + "***"


def _bloco_servidor():

    agora = int(time.time())

    return {
        "titulo": "Servidor no Render",
        "estado": "ok",
        "resumo": "No ar. Se esta página abriu, o Render está de pé.",
        "linhas": [
            ("No ar há", _tempo_curto(agora - _APP_INICIADO_EM)),
            ("Processo (pid)", str(os.getpid())),
            ("Python", sys.version.split()[0]),
            ("Hora aqui no servidor", _hora_br(agora)),
        ],
        "acao": None,
    }


def _bloco_corretora():

    iq = _g("_iq")

    conectada = False

    if iq is not None:
        try:
            conectada = bool(iq.check_connect())
        except Exception:
            conectada = False

    falhas = _g("_falhas_seguidas", 0)
    freio_ate = _g("_freio_ate", 0)
    descansando = max(0, int(freio_ate - time.time()))

    erro = _g("_ultimo_erro_conexao")
    erro_em = _g("_ultimo_erro_em", 0)

    lock_pego_em = _g("_lock_pego_em", 0)
    travado_ha = (
        int(time.time() - lock_pego_em) if lock_pego_em else 0
    )

    if conectada:
        estado = "ok"
        resumo = "Conectada. Os sinais podem nascer."
        acao = None
    elif descansando > 0:
        estado = "espera"
        resumo = (
            "Parada de castigo. Falhou "
            + str(falhas)
            + " vezes seguidas e está esperando "
            + _tempo_curto(descansando)
            + " antes de tentar de novo."
        )
        acao = (
            "Não precisa fazer nada. O vigia destrava sozinho "
            "quando o robô passa 10 minutos sem receber vela. "
            "Testar por cima dele força mais uma conexão numa "
            "hora em que a corretora já está engasgada."
        )
    else:
        estado = "ruim"
        resumo = "Sem conexão. Nenhum sinal sai enquanto isso."
        acao = (
            "Não precisa fazer nada. O vigia reconecta sozinho "
            "quando o robô passa 10 minutos sem receber vela. "
            "Veja a linha 'Última vela recebida' logo abaixo."
        )

    linhas = [
        ("Conectada agora", "sim" if conectada else "não"),
        ("Falhas seguidas", str(falhas)),
        (
            "Castigo (freio)",
            "solto" if descansando == 0 else _tempo_curto(descansando) + " restando",
        ),
        ("Conta usada", _email_mascarado()),
        (
            "Senha configurada",
            "sim" if os.getenv("IQ_PASSWORD") else "NÃO — falta IQ_PASSWORD no Render",
        ),
        (
            "Cadeado da conexão",
            "livre" if travado_ha == 0 else "preso há " + _tempo_curto(travado_ha),
        ),
        ("Threads travadas", str(_g("_threads_travadas", 0))),
        (
            "Última vela recebida",
            _tempo_curto(time.time() - _g("_ultima_vela_recebida", time.time()))
            + " atrás",
        ),
        (
            "Consertos do vigia",
            str(_g("_vigia_consertos", 0)) + " desde que o servidor ligou",
        ),
    ]

    if erro:
        linhas.append(("Último erro", erro))
        linhas.append(("Foi em", _hora_br(erro_em)))
    else:
        linhas.append(
            (
                "Último erro",
                "nada guardado (faça a edição 1 do cabeçalho deste arquivo)",
            )
        )

    return {
        "titulo": "IQ Option",
        "estado": estado,
        "resumo": resumo,
        "linhas": linhas,
        "acao": acao,
    }


def _bloco_worker():

    viva = any(
        t.name.startswith("dw-academy-worker") and t.is_alive()
        for t in threading.enumerate()
    )

    ultima = _g("_worker_ultima_volta", 0)
    parado_ha = int(time.time() - ultima) if ultima else 0

    # O robô dá uma volta a cada 3 minutos. Seis minutos sem
    # dar sinal de vida já é problema.
    atrasado = ultima and parado_ha > 360

    sequencia = _g("_sequencia_aberta")

    if sequencia:
        texto_sequencia = (
            str(sequencia.get("par"))
            + " · aberta há "
            + _tempo_curto(time.time() - sequencia.get("criado_em", 0))
        )
    else:
        texto_sequencia = "nenhuma"

    forex_ate = _g("_forex_fechado_ate", 0)
    forex_descanso = max(0, int(forex_ate - time.time()))

    if not viva:
        estado = "ruim"
        resumo = (
            "A thread do robô não está rodando. O Telegram fica "
            "mudo assim, mesmo com a corretora funcionando."
        )
        acao = (
            "Abra qualquer página do serviço para ele tentar "
            "subir de novo. Se continuar morto, reinicie o "
            "serviço no Render."
        )
    elif atrasado:
        estado = "ruim"
        resumo = (
            "A thread existe, mas a última volta foi há "
            + _tempo_curto(parado_ha)
            + ". Ela deveria dar uma volta a cada 3 minutos."
        )
        acao = "Provavelmente está presa esperando a corretora."
    else:
        estado = "ok"
        resumo = "Rodando. Ele é quem procura sinal e manda no grupo."
        acao = None

    return {
        "titulo": "Robô automático",
        "estado": estado,
        "resumo": resumo,
        "linhas": [
            ("Thread viva", "sim" if viva else "não"),
            (
                "Última volta",
                _tempo_curto(parado_ha) + " atrás" if ultima else "nunca registrada",
            ),
            ("Dono do worker (pid)", str(_g("_trava_worker_pid") or "--")),
            ("Próximo mercado", str(_g("_worker_proximo_mercado", "--"))),
            (
                "Forex descansando",
                "não" if forex_descanso == 0 else _tempo_curto(forex_descanso) + " restando",
            ),
            ("Operação em andamento", texto_sequencia),
        ],
        "acao": acao,
    }


def _texto_anti_loss():
    try:
        e = anti_loss_estado()
    except Exception:
        return "erro ao ler"
    regra = (
        "pausa " + str(ANTI_LOSS_PAUSA_MIN) + " min após LOSS · "
        + ("/".join(str(m) for m in ANTI_LOSS_PAUSAS) + " min a cada " + str(ANTI_LOSS_A_CADA)
           + " LOSS (com aviso) · " if ANTI_LOSS_A_CADA > 0 and ANTI_LOSS_PAUSAS else "")
        + ("stop com " + str(ANTI_LOSS_STOP_DIA) + " LOSS/dia"
           if ANTI_LOSS_STOP_DIA > 0 else "stop do dia desligado")
    )
    if e["bloqueado"]:
        hora = datetime.fromtimestamp(e["ate"], tz=FUSO_BR).strftime("%H:%M")
        nome = {"STOP": "🛑 STOP DO DIA", "PAUSA3": "⏸ PAUSA DE " + str(ANTI_LOSS_A_CADA) + " LOSS"}
        return nome.get(e["motivo"], "⏳ PAUSA") + \
            " até " + hora + " · LOSS hoje: " + str(e["loss_hoje"]) + " · " + regra
    return "ligado · LOSS hoje: " + str(e["loss_hoje"]) + " · " + regra


def _bloco_telegram():

    tem_token = bool(_g("TELEGRAM_BOT_TOKEN"))
    tem_chat = bool(_g("TELEGRAM_CHAT_ID"))

    imagens = _g("IMAGENS_TELEGRAM", {})

    faltando = [
        nome
        for nome, caminho in imagens.items()
        if not (caminho and os.path.isfile(caminho))
    ]

    if not tem_token or not tem_chat:
        estado = "ruim"
        resumo = "Falta configuração. Nada é enviado ao grupo."
        acao = (
            "No Render, em Environment, confira TELEGRAM_BOT_TOKEN "
            "e TELEGRAM_CHAT_ID."
        )
    elif faltando:
        estado = "espera"
        resumo = (
            "Configurado, mas "
            + str(len(faltando))
            + " imagem(ns) não estão no servidor. O texto vai, a "
            "figura não."
        )
        acao = "Suba os arquivos que faltam na raiz do repositório."
    else:
        estado = "ok"
        resumo = "Configurado e com todas as imagens no lugar."
        acao = None

    return {
        "titulo": "Telegram",
        "estado": estado,
        "resumo": resumo,
        "linhas": [
            ("Token do bot", "configurado" if tem_token else "FALTANDO"),
            ("Grupo (chat id)", "configurado" if tem_chat else "FALTANDO"),
            (
                "Grupo grátis",
                (
                    "ligado · listas às "
                    + ", ".join(f"{h}h" for h in _g("GRATIS_HORARIOS", []))
                )
                if _g("TELEGRAM_CHAT_ID_GRATIS")
                else "desligado (falta TELEGRAM_CHAT_ID_GRATIS)",
            ),
            ("Imagens faltando", ", ".join(faltando) if faltando else "nenhuma"),
            ("Cartões na fila", str(_g("_fila_telegram", 0))),
            (
                "Espera entre entradas",
                _tempo_curto(_g("TELEGRAM_ESPERA_ENTRE_ENTRADAS", 0)),
            ),
            (
                "Antecedência do aviso",
                str(_g("VELAS_ANTECEDENCIA", 0)) + " vela(s)",
            ),
            ("Anti-loss", _texto_anti_loss()),
        ],
        "acao": acao,
    }


def _bloco_banco():

    pronto = bool(_g("_DB_PRONTO"))

    total = 0
    pendentes = 0
    wins = 0
    losses = 0
    ultimo_sinal = "--"
    ultimo_resultado = "--"

    if pronto:
        try:
            with _db_lock:
                conexao = _conectar_db()

                linha = conexao.execute(
                    "SELECT COUNT(*) AS n FROM historico_sinais"
                ).fetchone()
                total = linha["n"] if linha else 0

                linha = conexao.execute(
                    "SELECT COUNT(*) AS n FROM historico_sinais "
                    "WHERE resultado IS NULL"
                ).fetchone()
                pendentes = linha["n"] if linha else 0

                corte = int(time.time()) - 86400

                linha = conexao.execute(
                    """
                    SELECT
                      SUM(resultado = 'WIN')  AS w,
                      SUM(resultado = 'LOSS') AS l
                      FROM historico_sinais
                     WHERE entrada_em >= ?
                    """,
                    (corte,),
                ).fetchone()

                if linha:
                    wins = linha["w"] or 0
                    losses = linha["l"] or 0

                linha = conexao.execute(
                    "SELECT par, entrada_em, sinal FROM historico_sinais "
                    "ORDER BY entrada_em DESC LIMIT 1"
                ).fetchone()

                if linha:
                    ultimo_sinal = (
                        str(linha["par"])
                        + " "
                        + str(linha["sinal"])
                        + " · "
                        + _hora_br(linha["entrada_em"])
                    )

                linha = conexao.execute(
                    "SELECT par, resultado, resolvido_em FROM historico_sinais "
                    "WHERE resultado IS NOT NULL "
                    "ORDER BY resolvido_em DESC LIMIT 1"
                ).fetchone()

                if linha:
                    ultimo_resultado = (
                        str(linha["par"])
                        + " "
                        + str(linha["resultado"])
                        + " · "
                        + _hora_br(linha["resolvido_em"])
                    )

                conexao.close()

        except Exception as erro:
            ultimo_sinal = "erro ao ler: " + str(erro)[:80]

    if not pronto:
        estado = "ruim"
        resumo = "Sem banco. O robô roda, mas não aprende nem confere resultado."
        acao = "Disco somente leitura no Render? Confira HISTORICO_DB."
    elif pendentes > 40:
        estado = "espera"
        resumo = (
            str(pendentes)
            + " sinais esperando resultado. Acima de 40 costuma ser "
            "fila entupida com sinal morto."
        )
        acao = "A limpeza diária resolve sozinha. Se não resolver, me avise."
    else:
        estado = "ok"
        resumo = "Gravando normalmente."
        acao = None

    return {
        "titulo": "Banco de histórico",
        "estado": estado,
        "resumo": resumo,
        "linhas": [
            ("Arquivo", str(_g("CAMINHO_DB", "--"))),
            ("Sinais guardados", str(total)),
            ("Esperando resultado", str(pendentes)),
            ("Últimas 24 h", str(wins) + " win · " + str(losses) + " loss"),
            ("Último sinal gravado", ultimo_sinal),
            ("Último resultado", ultimo_resultado),
        ],
        "acao": None if estado == "ok" else acao,
    }


def _bloco_teste():
    """Apaga o castigo e tenta logar na corretora AGORA.

    É o único bloco que mexe em alguma coisa, e só roda com
    ?testar=1 na URL. Serve para não esperar meia hora depois
    de corrigir a senha.
    """

    global _falhas_seguidas, _freio_ate

    _falhas_seguidas = 0
    _freio_ate = 0

    invalidar_conexao()

    inicio = time.time()

    try:
        conectar_com_timeout()
        duracao = round(time.time() - inicio, 1)

        return {
            "titulo": "Teste de login",
            "estado": "ok",
            "resumo": "Entrou na IQ Option em " + str(duracao) + "s.",
            "linhas": [
                ("Castigo", "apagado"),
                ("Resultado", "conexão aberta"),
            ],
            "acao": (
                "Pronto. Espere uns 3 minutos e o primeiro sinal "
                "deve aparecer no grupo."
            ),
        }

    except Exception as erro:
        duracao = round(time.time() - inicio, 1)

        return {
            "titulo": "Teste de login",
            "estado": "ruim",
            "resumo": "A corretora recusou, depois de " + str(duracao) + "s.",
            "linhas": [
                ("Castigo", "apagado antes de tentar"),
                ("Tipo do erro", type(erro).__name__),
                ("Resposta da corretora", str(erro)[:300]),
            ],
            "acao": (
                "Copie a linha acima. É ela que diz se é senha "
                "errada, código de verificação ou bloqueio."
            ),
        }


_CSS = """
:root { color-scheme: light; }
* { box-sizing: border-box; }
body {
  margin: 0; padding: 24px 16px 64px;
  font: 17px/1.5 -apple-system, "Segoe UI", Roboto, sans-serif;
  color: #15202b; background: #fbfbfa;
}
.wrap { max-width: 640px; margin: 0 auto; }
h1 { font-size: 26px; margin: 0 0 4px; font-weight: 650; }
.quando { color: #6b7883; margin: 0 0 28px; font-size: 15px; }
.peca {
  border-left: 5px solid #c8d0d6;
  padding: 2px 0 2px 16px; margin: 0 0 26px;
}
.peca.ok     { border-left-color: #0f7b3f; }
.peca.espera { border-left-color: #a8740a; }
.peca.ruim   { border-left-color: #b3261e; }
.peca h2 { font-size: 19px; margin: 0 0 2px; font-weight: 620; }
.estado { font-weight: 640; font-size: 15px; }
.ok     .estado { color: #0f7b3f; }
.espera .estado { color: #a8740a; }
.ruim   .estado { color: #b3261e; }
.resumo { margin: 4px 0 12px; }
table { width: 100%; border-collapse: collapse; }
td { padding: 6px 0; vertical-align: top; border-top: 1px solid #ebe9e5; }
td.rot { color: #6b7883; width: 42%; padding-right: 12px; font-size: 15px; }
td.val { word-break: break-word; }
.acao {
  margin: 12px 0 0; padding: 10px 12px;
  background: #f1f0ec; border-radius: 6px; font-size: 15px;
}
.botoes { margin: 0 0 32px; }
a.botao {
  display: inline-block; margin: 0 10px 10px 0; padding: 10px 16px;
  background: #15202b; color: #fff; text-decoration: none;
  border-radius: 6px; font-size: 15px;
}
a.botao.claro { background: #fff; color: #15202b; border: 1px solid #c8d0d6; }
.conta { color: #6b7883; font-size: 14px; margin-left: 4px; }
a.botao:focus-visible { outline: 3px solid #a8740a; outline-offset: 2px; }
"""

_PALAVRA_ESTADO = {
    "ok": "funcionando",
    "espera": "atenção",
    "ruim": "parado",
}


@app.get("/diagnostico")
def diagnostico():

    import html as _html

    testar = request.args.get("testar") == "1"

    # Olhar continua aberto. Só o TESTE (que força login) pede senha.
    if testar:
        bloqueio = _exigir_admin()
        if bloqueio:
            return bloqueio

    blocos = []

    if testar:
        blocos.append(_bloco_teste())

    for montar in (
        _bloco_servidor,
        _bloco_corretora,
        _bloco_worker,
        _bloco_telegram,
        _bloco_banco,
    ):
        try:
            blocos.append(montar())
        except Exception as erro:
            blocos.append({
                "titulo": montar.__name__,
                "estado": "ruim",
                "resumo": "Não consegui ler esta parte.",
                "linhas": [("Erro", str(erro)[:200])],
                "acao": None,
            })

    if request.args.get("json") == "1":
        return jsonify({
            "ok": True,
            "gerado_em": _hora_br(int(time.time())),
            "blocos": blocos,
        })

    partes = [
        "<!doctype html><html lang='pt-BR'><head>",
        "<meta charset='utf-8'>",
        "<meta name='viewport' content='width=device-width,initial-scale=1'>",
        "<title>Diagnóstico do robô</title>",
        "<style>", _CSS, "</style></head><body><div class='wrap'>",
        "<h1>Diagnóstico do robô</h1>",
        "<p class='quando'>Gerado em ", _hora_br(int(time.time())), "</p>",
        "<p class='botoes'>",
        "<a class='botao' href='/diagnostico'>Atualizar</a>",
        "<a class='botao claro' href='/diagnostico?testar=1'>",
        "Testar login agora</a>",
        "<span id='conta' class='conta'></span>",
        "</p>",
    ]

    # ------------------------------------------------------
    # ATUALIZAÇÃO SOZINHA
    # ------------------------------------------------------
    # A página se recarrega a cada 1 hora. Era 30 segundos,
    # mas o produtor preferiu mais espaçado.
    #
    # Isto só atualiza a TELA — não conserta nada. Quem
    # destrava o robô é o vigia (vigia_hora_em_hora), que roda
    # por dentro do servidor, com a página aberta ou fechada.
    #
    # NUNCA na página de teste (?testar=1). Ali o carregamento
    # APAGA O CASTIGO E FORÇA UM LOGIN — recarregar sozinho
    # viraria uma tentativa a cada 30 segundos, que é
    # exatamente o que deixa thread pendurada e piora a
    # situação quando a corretora está lenta.
    #
    # Por isso o endereço do recarregamento é sempre
    # "/diagnostico" puro: mesmo que você chegue aqui vindo do
    # teste, a próxima volta já é a versão que só observa.
    if not testar:
        partes.append(
            "<script>"
            "var s=3600;"
            "var e=document.getElementById('conta');"
            "setInterval(function(){"
            "  s--;"
            "  if(s<=0){ location.href='/diagnostico'; return; }"
            "  if(e){ var m=Math.floor(s/60), r=s%60;"
            "    e.textContent='atualiza em '+m+'min '+(r<10?'0':'')+r+'s'; }"
            "},1000);"
            "</script>"
        )

    for bloco in blocos:

        estado = bloco.get("estado", "espera")

        partes.append("<div class='peca " + estado + "'>")
        partes.append("<h2>" + _html.escape(bloco["titulo"]) + "</h2>")
        partes.append(
            "<p class='estado'>" + _PALAVRA_ESTADO.get(estado, "?") + "</p>"
        )
        partes.append(
            "<p class='resumo'>" + _html.escape(bloco.get("resumo") or "") + "</p>"
        )

        partes.append("<table>")
        for rotulo, valor in bloco.get("linhas", []):
            partes.append(
                "<tr><td class='rot'>"
                + _html.escape(str(rotulo))
                + "</td><td class='val'>"
                + _html.escape(str(valor))
                + "</td></tr>"
            )
        partes.append("</table>")

        if bloco.get("acao"):
            partes.append(
                "<p class='acao'>" + _html.escape(bloco["acao"]) + "</p>"
            )

        partes.append("</div>")

    partes.append("</div></body></html>")

    return "".join(partes)




# ============================================================
# TESTAR ATIVOS — CONFERE NOMES ANTES DE ADICIONAR
# ============================================================
#
# POR QUE ISTO EXISTE
#
# Quando se pede um ativo que não existe com aquele nome, a
# biblioteca da IQ Option TRAVA por dentro em vez de devolver
# erro. Cada nome travado gasta o orçamento de tempo inteiro
# da rodada e abandona uma thread do pool.
#
# Foi o que derrubou o painel de ações: nove nomes de palpite
# em doze. Quase toda rodada pegava vários travados e o painel
# ficava em "SERVIDOR ACORDANDO" para sempre.
#
# Esta rota testa os nomes SEM esse risco:
#
#   - cada nome roda na própria thread, criada só para ele
#   - não usa o pool compartilhado do app, então um nome
#     travado não tira vaga dos cards que o aluno está vendo
#   - o teste é um por vez, nunca vários em paralelo
#
# COMO USAR
#
#   1. Durante o pregão, abra /ativos e copie os nomes exatos.
#   2. Teste de 5 em 5:
#
#        /testar-ativos?nomes=AMAZON,GOOGLE,MICROSOFT
#
#   3. Só os que aparecerem em VERDE entram na lista
#      PARES_ACOES, lá em cima neste mesmo arquivo.
#
# QUANDO USAR
#
#   Ações só respondem durante o pregão da bolsa americana —
#   das 10:30 às 17:00 no horário de Brasília, dias úteis.
#   Fora disso TODOS voltam "mercado fechado", e o teste não
#   serve para nada.
# ============================================================


def _testar_um_ativo(iq, nome, segundos=8):
    """Pede poucas velas de um ativo, numa thread própria.

    Devolve um dicionário com o que aconteceu. Nunca levanta
    exceção: um nome ruim vira resultado ruim, não erro.
    """

    caixa = {}

    def _tentar():
        try:
            # 20 velas bastam para saber se o nome existe.
            # Pedir 100 só faria a espera ser maior.
            velas = buscar_candles(iq, nome, 20)
            caixa["velas"] = velas or []
        except Exception as erro:
            caixa["erro"] = type(erro).__name__ + ": " + str(erro)[:150]

    inicio = time.time()

    thread = threading.Thread(target=_tentar, daemon=True)
    thread.start()
    thread.join(timeout=segundos)

    duracao = round(time.time() - inicio, 1)

    # TRAVOU: a thread continua pendurada e nunca vai voltar.
    # É exatamente este caso que não pode entrar em PARES_ACOES.
    if thread.is_alive():
        return {
            "nome": nome,
            "estado": "ruim",
            "veredito": "TRAVOU",
            "detalhe": (
                "Não respondeu em " + str(duracao) + "s. Este nome "
                "trava a biblioteca — NÃO adicione."
            ),
        }

    if caixa.get("erro"):
        return {
            "nome": nome,
            "estado": "ruim",
            "veredito": "ERRO",
            "detalhe": caixa["erro"],
        }

    velas = caixa.get("velas") or []

    if not velas:
        return {
            "nome": nome,
            "estado": "ruim",
            "veredito": "SEM DADOS",
            "detalhe": (
                "Respondeu, mas não veio vela nenhuma. Nome "
                "provavelmente errado."
            ),
        }

    # Vela velha = pregão fechado, não nome errado. São coisas
    # diferentes e o texto precisa dizer qual é qual.
    atraso = int(time.time()) - velas[-1]["to"]

    if atraso > 180:
        return {
            "nome": nome,
            "estado": "espera",
            "veredito": "MERCADO FECHADO",
            "detalhe": (
                "O nome existe e respondeu em " + str(duracao) + "s, "
                "mas a última vela tem " + str(atraso // 60) + " min. "
                "Teste de novo durante o pregão."
            ),
        }

    return {
        "nome": nome,
        "estado": "ok",
        "veredito": "PODE ADICIONAR",
        "detalhe": (
            str(len(velas)) + " velas em " + str(duracao) + "s, "
            "dado fresco. Nome confirmado."
        ),
    }


@app.get("/testar-ativos")
def testar_ativos():

    bloqueio = _exigir_admin()
    if bloqueio:
        return bloqueio

    import html as _html

    bruto = (request.args.get("nomes") or "").strip()

    nomes = [
        n.strip().upper()
        for n in bruto.split(",")
        if n.strip()
    ]

    # Teto de 5: cada nome pode levar 8s no pior caso. Mais que
    # isso e a resposta passaria do tempo do gunicorn.
    nomes = nomes[:5]

    resultados = []
    aviso = None

    if not nomes:
        aviso = (
            "Passe os nomes na URL, separados por vírgula. "
            "Exemplo: /testar-ativos?nomes=AMAZON,GOOGLE"
        )
    else:
        try:
            iq = conectar_com_timeout()
            for nome in nomes:
                resultados.append(_testar_um_ativo(iq, nome))
        except Exception as erro:
            aviso = "Não consegui conectar à corretora: " + str(erro)[:150]

    if request.args.get("json") == "1":
        return jsonify({
            "ok": True,
            "aviso": aviso,
            "resultados": resultados,
        })

    cores = {"ok": "#0f7b3f", "espera": "#a8740a", "ruim": "#b3261e"}

    partes = [
        "<!doctype html><html lang='pt-BR'><head><meta charset='utf-8'>",
        "<meta name='viewport' content='width=device-width,initial-scale=1'>",
        "<title>Testar ativos</title><style>",
        "body{margin:0;padding:24px 16px 64px;background:#fbfbfa;",
        "color:#15202b;font:17px/1.5 -apple-system,'Segoe UI',",
        "Roboto,sans-serif}.wrap{max-width:640px;margin:0 auto}",
        "h1{font-size:26px;margin:0 0 20px;font-weight:650}",
        ".item{border-left:5px solid #c8d0d6;padding:2px 0 2px 16px;",
        "margin:0 0 22px}.nome{font-size:19px;font-weight:620;",
        "font-family:ui-monospace,monospace}.vd{font-weight:640;",
        "font-size:15px}.det{margin:4px 0 0;font-size:15px}",
        ".aviso{padding:12px 14px;background:#f1f0ec;border-radius:6px}",
        "</style></head><body><div class='wrap'>",
        "<h1>Testar ativos</h1>",
    ]

    if aviso:
        partes.append(
            "<p class='aviso'>" + _html.escape(aviso) + "</p>"
        )

    for item in resultados:

        cor = cores.get(item["estado"], "#c8d0d6")

        partes.append(
            "<div class='item' style='border-left-color:" + cor + "'>"
        )
        partes.append(
            "<div class='nome'>" + _html.escape(item["nome"]) + "</div>"
        )
        partes.append(
            "<div class='vd' style='color:" + cor + "'>"
            + _html.escape(item["veredito"]) + "</div>"
        )
        partes.append(
            "<p class='det'>" + _html.escape(item["detalhe"]) + "</p>"
        )
        partes.append("</div>")

    if resultados:
        aprovados = [
            i["nome"] for i in resultados if i["estado"] == "ok"
        ]

        if aprovados:
            partes.append(
                "<p class='aviso'>Para o app.py, dentro de "
                "PARES_ACOES:<br><br><code>"
                + _html.escape(
                    ",<br>".join('    "' + n + '"' for n in aprovados)
                )
                + "</code></p>"
            )
        else:
            partes.append(
                "<p class='aviso'>Nenhum nome aprovado desta vez. "
                "Não adicione nada à lista.</p>"
            )

    partes.append("</div></body></html>")

    return "".join(partes)


# ============================================================
# EXECUÇÃO
# ============================================================

# ============================================================
# AUDITOR — O CARD "AUDITOR" DO ACADEMY, MORANDO AQUI DENTRO
# ============================================================
#
# Até 16/10/2026 o Auditor era um serviço separado no Render
# (dw-auditor). Os dois dividiam as 750 horas grátis do mês, e a
# conta acabou no dia 16. Agora ele mora aqui, com as rotas em
# /auditor/..., e usa a MESMA conexão com a IQ Option que o robô.
#
# O código dele está no arquivo auditor.py, ao lado deste.
#
# O try/except é de propósito: se o auditor.py faltar ou tiver
# algum problema, o robô do Telegram continua funcionando normal.
# O motivo aparece no log do Render.
try:
    from auditor import criar_auditor

    app.register_blueprint(
        criar_auditor(
            conectar=conectar_com_timeout,
            buscar=buscar_candles_com_timeout,
            pares_otc=PARES,
            pares_forex=PARES_FOREX,
            pares_cripto=PARES_ACOES,
            forex_aberto=_forex_no_horario,
        )
    )
    print("AUDITOR: ligado em /auditor")
except Exception as _erro_auditor:
    print("AUDITOR: não carregou —", _erro_auditor)


# ============================================================
# MT4 -> TELEGRAM (rota /mt4/sinal)
# ============================================================
# O EA DWT_EnviarSinais (MetaTrader 4) manda os sinais dos
# indicadores DWT para ca, e daqui vao para o Telegram com as
# mesmas imagens do robo. O codigo fica no mt4.py, ao lado deste.
# Mesmo esquema do auditor: se o mt4.py faltar ou der erro,
# o robo continua funcionando normal.
try:
    from mt4 import criar_mt4

    app.register_blueprint(
        criar_mt4(
            enviar_foto=enviar_telegram_foto,
            imagens=IMAGENS_TELEGRAM,
            nome_bonito=nome_bonito,
            chat_vip=TELEGRAM_CHAT_ID,
            chat_gratis=TELEGRAM_CHAT_ID_GRATIS,
            # O MT4 segue as MESMAS regras do robô: uma operação por
            # vez, espera entre sinais, anti-loss e listas do grátis.
            ajudantes={
                "pode_enviar": pode_enviar_sinal_agora,
                "encerrar": encerrar_sequencia,
                "avisar_pausa": anti_loss_avisar_pausa,
                "gratis_sinal": gratis_copiar_sinal_mt4,
                "gratis_resultado": gratis_ao_enviar_resultado,
                "conectar_db": _conectar_db,
                "db_lock": _db_lock,
                "db_pronto": _DB_PRONTO,
            },
        )
    )
    print("MT4: ligado em /mt4/sinal")
except Exception as _erro_mt4:
    print("MT4: não carregou —", _erro_mt4)


# ============================================================
# MENSAGEM COM BOTÃO (ex.: comprar o curso) — /admin/botao
# ============================================================
# 18/12/2026, pedido do dono: um botão no Telegram que abre a página
# de compra do curso, como os canais que têm "🎁 R$5.000 BÔNUS" na
# mensagem fixada. O app do Telegram não cria botão; só bot cria.
#
# Esta página (com a senha ADMIN_SENHA) deixa o dono escrever a
# mensagem, o texto do botão e o link, escolher o grupo (pago, grátis
# ou os dois) e, se quiser, FIXAR. O bot precisa ser administrador do
# grupo com permissão de "Fixar mensagens".
#
# A mensagem vai como texto simples (sem HTML), para nenhum < ou &
# do texto fazer o Telegram recusar. O formulário leva um código do
# dia (tirado da ADMIN_SENHA), para outro site não conseguir postar
# usando a senha que o navegador já guardou.

def _codigo_form_botao():
    dia = datetime.now(FUSO_BR).strftime("%Y-%m-%d")
    return hmac.new(ADMIN_SENHA.encode(), ("botao|" + dia).encode(), "sha256").hexdigest()[:32]


def _pagina_botao(aviso=""):
    import html as _h

    grupos = []
    if TELEGRAM_CHAT_ID:
        grupos.append(("pago", "Grupo pago (VIP)"))
    if TELEGRAM_CHAT_ID_GRATIS:
        grupos.append(("gratis", "Grupo grátis"))
    if len(grupos) == 2:
        grupos.append(("os_dois", "Os dois grupos"))

    opcoes = "".join(
        f"<label class='op'><input type='radio' name='grupo' value='{v}'"
        f"{' checked' if i == 0 else ''}> {_h.escape(n)}</label>"
        for i, (v, n) in enumerate(grupos)
    ) or "<p class='erro'>Nenhum grupo configurado no Render.</p>"

    return f"""<!DOCTYPE html>
<html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Mensagem com botão</title>
<style>
 body{{font-family:system-ui,Segoe UI,Arial,sans-serif;background:#0f1722;color:#e8eef6;margin:0;padding:18px}}
 .caixa{{max-width:560px;margin:0 auto;background:#17212f;border:1px solid #2a3a50;border-radius:14px;padding:20px}}
 h1{{font-size:20px;margin:0 0 4px}} p.sub{{color:#9fb0c6;margin:0 0 16px;font-size:14px}}
 label.t{{display:block;font-weight:600;margin:14px 0 6px}}
 input[type=text],input[type=url],textarea{{width:100%;box-sizing:border-box;padding:10px;border-radius:8px;border:1px solid #2f4560;background:#0f1722;color:#e8eef6;font-size:15px}}
 textarea{{min-height:120px;resize:vertical}}
 .op{{display:block;margin:6px 0}} .linha{{margin-top:14px}}
 button{{margin-top:18px;width:100%;padding:12px;border:0;border-radius:10px;background:#2f80ed;color:#fff;font-size:16px;font-weight:700;cursor:pointer}}
 .aviso{{padding:12px;border-radius:10px;margin-bottom:14px;background:#1f3b2b;border:1px solid #2f6b47;white-space:pre-line}}
 .erro{{background:#3b1f24;border-color:#6b2f3a}}
 .previa{{margin-top:18px;background:#0f1722;border:1px dashed #2f4560;border-radius:10px;padding:12px}}
 .previa .msg{{white-space:pre-wrap}} .previa .btn{{margin-top:10px;text-align:center;background:#2b5278;border-radius:8px;padding:9px;font-weight:600}}
</style></head><body><div class="caixa">
<h1>📌 Mensagem com botão</h1>
<p class="sub">O bot manda a mensagem com um botão de link. Ex.: botão para comprar o curso.</p>
{aviso}
<form method="post" action="/admin/botao">
<input type="hidden" name="codigo" value="{_codigo_form_botao()}">
<label class="t">Grupo</label>{opcoes}
<label class="t" for="msg">Mensagem</label>
<textarea id="msg" name="mensagem" maxlength="3500" required placeholder="🎓 Curso Deaf Wisdom Academy&#10;Aprenda a operar com método e gestão.&#10;Vagas abertas!"></textarea>
<label class="t" for="txt">Texto do botão</label>
<input id="txt" type="text" name="texto_botao" maxlength="40" required placeholder="🎓 COMPRAR O CURSO">
<label class="t" for="lnk">Link do botão (abre ao clicar)</label>
<input id="lnk" type="url" name="link" required placeholder="https://...">
<label class="op linha"><input type="checkbox" name="fixar" value="1" checked> Fixar a mensagem no grupo</label>
<div class="previa"><div class="msg" id="pm">(prévia da mensagem)</div><div class="btn" id="pb">(botão)</div></div>
<button type="submit">Enviar ao Telegram</button>
</form></div>
<script>
 const m=document.getElementById('msg'),t=document.getElementById('txt'),pm=document.getElementById('pm'),pb=document.getElementById('pb');
 function atual(){{pm.textContent=m.value||'(prévia da mensagem)';pb.textContent=(t.value||'(botão)')+' ↗';}}
 m.addEventListener('input',atual);t.addEventListener('input',atual);
</script></body></html>"""


@app.route("/admin/botao", methods=["GET", "POST"])
def admin_botao():

    bloqueio = _exigir_admin()
    if bloqueio:
        return bloqueio

    import html as _h

    if request.method == "GET":
        return Response(_pagina_botao(), mimetype="text/html")

    def _voltar(texto, erro=True):
        classe = "aviso erro" if erro else "aviso"
        return Response(
            _pagina_botao(f"<div class='{classe}'>{_h.escape(texto)}</div>"),
            mimetype="text/html",
        )

    codigo = request.form.get("codigo", "")
    if not hmac.compare_digest(codigo.encode(), _codigo_form_botao().encode()):
        return _voltar("A página ficou velha. Abra de novo e envie outra vez.")

    mensagem = (request.form.get("mensagem") or "").strip()
    texto_botao = (request.form.get("texto_botao") or "").strip()
    link = (request.form.get("link") or "").strip()
    fixar = request.form.get("fixar") == "1"
    grupo = request.form.get("grupo") or ""

    if not mensagem or len(mensagem) > 3500:
        return _voltar("Escreva a mensagem (até 3500 letras).")
    if not texto_botao or len(texto_botao) > 40:
        return _voltar("Escreva o texto do botão (até 40 letras).")
    if not link.lower().startswith(("https://", "http://")) or any(c.isspace() for c in link):
        return _voltar("O link precisa começar com https:// e não pode ter espaço.")

    destinos = []
    if grupo in ("pago", "os_dois") and TELEGRAM_CHAT_ID:
        destinos.append(("Grupo pago", TELEGRAM_CHAT_ID))
    if grupo in ("gratis", "os_dois") and TELEGRAM_CHAT_ID_GRATIS:
        destinos.append(("Grupo grátis", TELEGRAM_CHAT_ID_GRATIS))
    if not destinos or not TELEGRAM_BOT_TOKEN:
        return _voltar("Grupo não configurado no Render.")

    linhas = []
    tudo_ok = True

    for nome, chat in destinos:

        estado, dados = _post_telegram(
            "sendMessage",
            tentativas=2,
            json={
                "chat_id": chat,
                "text": mensagem,
                "disable_web_page_preview": True,
                "reply_markup": {"inline_keyboard": [[{"text": texto_botao, "url": link}]]},
            },
        )

        if estado != ENVIADO:
            tudo_ok = False
            linhas.append(f"❌ {nome}: não foi ({estado}). Confira o link e se o bot está no grupo.")
            continue

        texto = f"✅ {nome}: mensagem com botão enviada."

        if fixar:
            try:
                id_msg = int(dados["result"]["message_id"])
            except Exception:
                id_msg = None

            estado_fixar = FALHOU
            if id_msg:
                estado_fixar, _ = _post_telegram(
                    "pinChatMessage",
                    tentativas=2,
                    json={"chat_id": chat, "message_id": id_msg, "disable_notification": True},
                )

            if estado_fixar == ENVIADO:
                texto += " 📌 Fixada."
            else:
                tudo_ok = False
                texto += " ⚠️ Não fixou: dê ao bot a permissão \"Fixar mensagens\" e fixe à mão."

        linhas.append(texto)

    print("BOTAO:", " | ".join(linhas))

    return _voltar("\n".join(linhas), erro=not tudo_ok)


if __name__ == "__main__":

    porta = int(
        os.getenv(
            "PORT",
            "10000"
        )
    )

    app.run(
        host="0.0.0.0",
        port=porta
    )
