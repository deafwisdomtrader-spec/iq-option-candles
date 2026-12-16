# ============================================================
# MT4 -> TELEGRAM  (rota /mt4/sinal)
# ============================================================
#
# O EA "DWT_EnviarSinais" (MetaTrader 4) manda para ca os sinais
# dos indicadores DWT (Arrow Sniper, Sinais OTC, MHI, Resultado)
# e depois o resultado de cada entrada. Esta rota confere a senha
# e repassa para o Telegram, com as mesmas imagens do robo.
#
# Fica num arquivo separado (igual o auditor.py): se der qualquer
# problema aqui, o robo do Telegram continua funcionando normal.
#
# REGRAS (iguais as do robo, para o grupo nao virar bagunca):
#   - UMA operacao por vez: se o robo (ou outro sinal do MT4) esta
#     no meio de uma entrada/gale, o sinal do MT4 NAO vai.
#   - Respeita a espera entre entradas e a pausa do anti-loss.
#   - O LOSS final do MT4 tambem conta no anti-loss.
#   - Resultado so vai se a ENTRADA foi mesmo ao grupo.
#   - Nao repete: fica gravado no banco (tabela mt4_sinais), entao
#     nem um deploy faz sair duplicado.
#   - Grupo gratis: so dentro das listas de 5 sinais.
#
# VARIAVEIS NO RENDER (Settings -> Environment):
#   MT4_TOKEN    -> senha secreta. A MESMA senha vai no EA do MT4.
#                   Sem ela a rota recusa tudo (so o teste responde).
#   MT4_DESTINO  -> para onde vao os sinais do MT4:
#                     vip    = grupo pago (TELEGRAM_CHAT_ID)   [padrao]
#                     gratis = grupo gratis, dentro das listas de 5
#                     ambos  = os dois (o gratis so nas listas)
#                     nenhum = recebe, mas nao manda (para testar)
#   MT4_CHAT_ID  -> (opcional) id de outro grupo so para o MT4.
#                   Se existir, ganha do MT4_DESTINO. Como e outro
#                   grupo, ai NAO usa a trava nem o anti-loss do robo.
#
# FORMATO QUE O EA MANDA (POST, JSON):
#   sinal:     {"token","tipo":"sinal","par","direcao":"CALL|PUT",
#               "tf":1,"indicador":"SNIPER","entrada":<epoch UTC>,"conta"}
#   resultado: {"token","tipo":"resultado","par","direcao","tf",
#               "indicador","entrada","resultado":"WIN|LOSS|EMPATE",
#               "etapa":0|1|2,"conta"}
#   teste:     {"teste":true, ...}  -> responde OK sem mandar nada
#
# ATENCAO: "entrada" tem que ser em UTC. No EA use TimeGMT(), nao
# TimeCurrent() (que e a hora da corretora).
# ============================================================

import hmac
import html
import os
import threading
import time
from datetime import datetime, timezone, timedelta

from flask import Blueprint, jsonify, request

FUSO_BR = timezone(timedelta(hours=-3))

NOMES_INDICADOR = {
    "SNIPER": "Arrow Sniper",
    "OTC": "Sinais OTC",
    "MHI": "MHI",
    "RES": "Resultado",
    "TESTE": "Teste",
}

# Tempos de vela aceitos (minutos).
TF_VALIDOS = (1, 5, 15, 30, 60)


def criar_mt4(enviar_foto, imagens, nome_bonito, chat_vip, chat_gratis, ajudantes=None):
    """Cria a rota /mt4/sinal.

    enviar_foto  -> enviar_telegram_foto(imagem, caption, chat_id) do app.py
                    (devolve True se o cartao entrou na fila)
    imagens      -> IMAGENS_TELEGRAM do app.py (call, put, win, loss...)
    nome_bonito  -> nome_bonito(par) do app.py
    ajudantes    -> funcoes do app.py para seguir as regras do robo:
                    pode_enviar, encerrar, avisar_pausa, gratis_sinal,
                    gratis_resultado, conectar_db, db_lock, db_pronto
    """

    aj = ajudantes or {}

    bp = Blueprint("mt4", __name__)

    token_certo = (os.getenv("MT4_TOKEN") or "").strip()
    destino = (os.getenv("MT4_DESTINO") or "vip").strip().lower()
    chat_proprio = (os.getenv("MT4_CHAT_ID") or "").strip()

    # Grupo do robo = grupo pago e/ou gratis. Ai vale a trava.
    usa_grupo_robo = not chat_proprio and destino in ("vip", "gratis", "ambos")
    manda_vip = usa_grupo_robo and destino in ("vip", "ambos") and bool(chat_vip)
    manda_gratis = usa_grupo_robo and destino in ("gratis", "ambos") and bool(chat_gratis)

    # RESULTADO_POR_HORA ligado (padrao): o VIP nao recebe o resultado
    # de cada sinal; o app.py manda uma imagem WIN x LOSS por hora.
    por_hora = (os.getenv("RESULTADO_POR_HORA") or "1").strip() != "0"

    # ---------------------------------------------------------
    # BANCO (com reserva na memoria se o banco falhar)
    # ---------------------------------------------------------
    memoria = {}
    trava_memoria = threading.Lock()
    db_ok = bool(aj.get("db_pronto") and aj.get("conectar_db") and aj.get("db_lock") is not None)

    def _db(sql, params=(), buscar=False):
        """Roda um SQL. Devolve linhas (buscar) ou rowcount. None = erro."""
        if not db_ok:
            return None
        try:
            with aj["db_lock"]:
                con = aj["conectar_db"]()
                try:
                    cur = con.execute(sql, params)
                    if buscar:
                        return cur.fetchall()
                    con.commit()
                    return cur.rowcount
                finally:
                    con.close()
        except Exception as erro:
            print("MT4: erro no banco —", erro)
            return None

    def _gravar_sinal(par, entrada, indicador, direcao, duracao):
        """True = sinal novo. False = repetido."""
        n = _db(
            "INSERT OR IGNORE INTO mt4_sinais "
            "(par, entrada_em, indicador, sinal, duracao, no_grupo_robo, criado_em) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (par, entrada, indicador, direcao, duracao, 1 if usa_grupo_robo else 0, int(time.time())),
        )
        if n is not None:
            return n > 0
        chave = (par, entrada, indicador)
        with trava_memoria:
            agora = time.time()
            for k in [k for k, v in memoria.items() if agora - v["criado"] > 3 * 3600]:
                memoria.pop(k, None)
            if chave in memoria:
                return False
            memoria[chave] = {"criado": agora, "avisado": False, "resultado": None}
            return True

    def _marcar_avisado(par, entrada, indicador):
        n = _db(
            "UPDATE mt4_sinais SET avisado = 1 WHERE par = ? AND entrada_em = ? AND indicador = ?",
            (par, entrada, indicador),
        )
        if n is None:
            with trava_memoria:
                if (par, entrada, indicador) in memoria:
                    memoria[(par, entrada, indicador)]["avisado"] = True

    def _ler_sinal(par, entrada, indicador):
        """dict {avisado, resultado} ou None se o sinal nao existe."""
        linhas = _db(
            "SELECT avisado, resultado_final FROM mt4_sinais "
            "WHERE par = ? AND entrada_em = ? AND indicador = ?",
            (par, entrada, indicador),
            buscar=True,
        )
        if linhas is not None:
            if not linhas:
                return None
            return {"avisado": bool(linhas[0]["avisado"]), "resultado": linhas[0]["resultado_final"]}
        with trava_memoria:
            m = memoria.get((par, entrada, indicador))
            return {"avisado": m["avisado"], "resultado": m["resultado"]} if m else None

    def _gravar_resultado(par, entrada, indicador, res, etapa):
        """True so na primeira vez (o EA pode repetir)."""
        n = _db(
            "UPDATE mt4_sinais SET resultado_final = ?, etapa = ? "
            "WHERE par = ? AND entrada_em = ? AND indicador = ? AND resultado_final IS NULL",
            (res, etapa, par, entrada, indicador),
        )
        if n is not None:
            return n > 0
        with trava_memoria:
            m = memoria.get((par, entrada, indicador))
            if not m or m["resultado"]:
                return False
            m["resultado"] = res
            return True

    # ---------------------------------------------------------
    def _par_normal(par):
        p = str(par or "").upper().strip()
        # MT4 da corretora: "EURUSD-OTCi" -> "EURUSD-OTC"
        if p.endswith("-OTCI"):
            p = p[:-1]
        return p[:30]

    def _par_bonito(par):
        try:
            nome = nome_bonito(par)
        except Exception:
            nome = par
        return html.escape(str(nome))

    def _mercado(par):
        return "OTC" if "OTC" in str(par).upper() else "FOREX"

    def _hora(entrada):
        try:
            return datetime.fromtimestamp(int(entrada), tz=FUSO_BR).strftime("%H:%M")
        except Exception:
            return "--:--"

    def _caption_sinal(d):
        sinal = d["direcao"]
        emoji = "🟢" if sinal == "CALL" else "🔴"
        ind = html.escape(NOMES_INDICADOR.get(d["indicador"], d["indicador"]))
        linha = html.escape(d.get("linha") or "")
        return (
            f"{emoji} <b>{sinal} CONFIRMADO</b> · {_par_bonito(d['par'])}\n"
            "────────────\n"
            f"🏛 Mercado  {_mercado(d['par'])}\n"
            f"⏰ Entrada  {_hora(d['entrada'])}\n"
            f"⏱ Duração  M{d['tf']}\n\n"
            f"📊 Indicador  {ind} (MT4)\n"
            + (f"📍 Na linha  {linha}\n" if linha else "")
            + "\n"
            "🔁 Martingale: até G2 (opcional)\n"
            "⚠️ <i>Alerta técnico e educacional.</i>"
        )

    def _resultado(d):
        par = _par_bonito(d["par"])
        hora = _hora(d["entrada"])
        sinal = d["direcao"]
        tf = d["tf"]
        res = d["resultado"]
        etapa = d["etapa"]

        if res == "WIN":
            if etapa == 0:
                img, titulo, linha, rod = imagens.get("win"), "WIN", "", "\n🔥 Entrada vencedora."
            elif etapa == 1:
                img, titulo, linha, rod = imagens.get("win_g1"), "WIN 1G", "🔁 Recuperado em G1\n", "\n🔥 Recuperado no gale 1."
            else:
                img, titulo, linha, rod = imagens.get("win_g2"), "WIN 2G", "🔁 Recuperado em G2\n", "\n🔥 Recuperado no gale 2."
            return img, (
                f"✅ <b>{titulo}</b> · {par}\n"
                "────────────\n"
                f"↩️ Entrada das {hora}\n"
                f"📌 Direção {sinal} · M{tf}\n"
                f"{linha}{rod}"
            )

        if res == "EMPATE":
            return imagens.get("empate"), (
                f"⚪ <b>EMPATE</b> · {par}\n"
                "────────────\n"
                f"↩️ Entrada das {hora}\n"
                f"📌 Direção {sinal} · M{tf}\n"
                "\n➖ Vela fechou no mesmo preço."
            )

        etapas = {0: "entrada", 1: "entrada + G1"}.get(etapa, "entrada + G1 + G2")
        return imagens.get("loss"), (
            f"❌ <b>LOSS</b> · {par}\n"
            "────────────\n"
            f"↩️ Entrada das {hora}\n"
            f"📌 Direção {sinal} · M{tf}\n"
            f"🔁 Etapas  {etapas}\n"
            "\n⛔ Sequência encerrada."
        )

    def _chama(nome, *args, **kwargs):
        """Chama um ajudante do app.py sem deixar um erro derrubar a rota."""
        f = aj.get(nome)
        if not f:
            return None
        try:
            return f(*args, **kwargs)
        except Exception as erro:
            print("MT4: erro em", nome, "—", erro)
            return None

    # ---------------------------------------------------------
    @bp.get("/mt4/sinal")
    def mt4_status():
        """Abrir no navegador mostra se a rota esta pronta.
        Nao mostra para quais grupos vai (isso e informacao interna)."""
        return jsonify({
            "ok": True,
            "rota": "/mt4/sinal",
            "senha_configurada": bool(token_certo),
        })

    @bp.post("/mt4/sinal")
    def mt4_sinal():
        d = request.get_json(silent=True) or {}

        # Teste do script DWT_TesteRender: responde OK, nao manda nada.
        if d.get("teste"):
            return jsonify({
                "ok": True,
                "teste": True,
                "senha_configurada": bool(token_certo),
                "mensagem": "Rota /mt4/sinal pronta.",
            })

        if not token_certo:
            return jsonify({"ok": False, "erro": "MT4_TOKEN nao configurado no Render"}), 503

        token = str(d.get("token") or request.headers.get("X-DWT-Token") or "")
        # Compara em bytes: assim senha com acento nao da erro 500.
        if not hmac.compare_digest(token.encode("utf-8"), token_certo.encode("utf-8")):
            return jsonify({"ok": False, "erro": "senha errada"}), 401

        tipo = str(d.get("tipo") or "").lower()
        direcao = str(d.get("direcao") or "").upper()
        par = _par_normal(d.get("par"))
        indicador = str(d.get("indicador") or "MT4").upper().strip()[:20]
        try:
            entrada = int(d.get("entrada") or 0)
            tf = int(d.get("tf") or 1)
        except (TypeError, ValueError):
            return jsonify({"ok": False, "erro": "entrada/tf invalidos"}), 400

        if tipo not in ("sinal", "resultado") or direcao not in ("CALL", "PUT") or not par or entrada <= 0:
            return jsonify({"ok": False, "erro": "dados incompletos"}), 400

        if tf not in TF_VALIDOS:
            return jsonify({"ok": False, "erro": "tf invalido (use 1, 5, 15, 30 ou 60)"}), 400

        dados = {"par": par, "direcao": direcao, "tf": tf, "indicador": indicador, "entrada": entrada,
                 "linha": str(d.get("linha") or "")[:40]}

        if tipo == "sinal":
            return _tratar_sinal(dados)
        return _tratar_resultado(dados, d)

    # ---------------------------------------------------------
    def _tratar_sinal(dados):
        par, entrada, indicador, direcao, tf = (
            dados["par"], dados["entrada"], dados["indicador"], dados["direcao"], dados["tf"])

        # Sinal com mais de 10 minutos de atraso nao vai (entrada ja passou).
        if time.time() - entrada > 600:
            return jsonify({"ok": False, "erro": "sinal velho, nao enviado"}), 200

        if not _gravar_sinal(par, entrada, indicador, direcao, tf * 60):
            return jsonify({"ok": True, "repetido": True})

        if not chat_proprio and not usa_grupo_robo:
            # MT4_DESTINO=nenhum: so testa, nao manda nada.
            print("MT4: sinal", indicador, par, direcao, _hora(entrada), "-> nenhum grupo (MT4_DESTINO=nenhum)")
            return jsonify({"ok": True, "enviado_para": 0})

        img = imagens.get("call" if direcao == "CALL" else "put")
        caption = _caption_sinal(dados)

        # Grupo proprio do MT4: sem trava do robo.
        if chat_proprio:
            if enviar_foto(img, caption, chat_id=chat_proprio):
                _marcar_avisado(par, entrada, indicador)
                print("MT4: sinal", indicador, par, direcao, _hora(entrada), "-> grupo do MT4")
                return jsonify({"ok": True, "enviado_para": 1})
            return jsonify({"ok": False, "enviado_para": 0, "motivo": "fila do Telegram cheia"})

        # Grupo do robo: mesma trava (uma operacao por vez + anti-loss).
        if aj.get("pode_enviar"):
            livre = _chama("pode_enviar", par, entrada, direcao,
                           duracao_vela=tf * 60, origem="mt4")
            if not livre:
                print("MT4: sinal", indicador, par, direcao, _hora(entrada),
                      "NAO enviado — robo ocupado, esperando ou em pausa do anti-loss")
                return jsonify({"ok": True, "enviado_para": 0,
                                "motivo": "operacao em andamento, espera ou anti-loss"})

        enviados = 0
        if manda_vip and enviar_foto(img, caption, chat_id=chat_vip):
            enviados += 1
        if manda_gratis and _chama("gratis_sinal", par, entrada, direcao, caption, img):
            enviados += 1

        if enviados:
            _marcar_avisado(par, entrada, indicador)
        else:
            # Nada saiu (fila cheia ou lista do gratis fechada/cheia):
            # solta a trava para nao segurar o robo a toa.
            _chama("encerrar", par, entrada)

        print("MT4: sinal", indicador, par, direcao, _hora(entrada), "->", enviados, "grupo(s)")
        return jsonify({"ok": True, "enviado_para": enviados})

    # ---------------------------------------------------------
    def _tratar_resultado(dados, d):
        par, entrada, indicador, direcao = (
            dados["par"], dados["entrada"], dados["indicador"], dados["direcao"])

        res = str(d.get("resultado") or "").upper()
        if res not in ("WIN", "LOSS", "EMPATE"):
            return jsonify({"ok": False, "erro": "resultado invalido"}), 400
        try:
            etapa = max(0, min(2, int(d.get("etapa") or 0)))
        except (TypeError, ValueError):
            etapa = 0
        dados["resultado"] = res
        dados["etapa"] = etapa

        registro = _ler_sinal(par, entrada, indicador)

        # O grupo nunca viu a entrada: nao manda o resultado.
        if not registro or not registro["avisado"]:
            print("MT4: resultado", indicador, par, _hora(entrada), res,
                  "NAO enviado — a entrada nao foi ao grupo")
            return jsonify({"ok": True, "enviado_para": 0, "motivo": "entrada nao foi ao grupo"})

        if not _gravar_resultado(par, entrada, indicador, res, etapa):
            return jsonify({"ok": True, "repetido": True})

        img, caption = _resultado(dados)
        enviados = 0

        if chat_proprio:
            if enviar_foto(img, caption, chat_id=chat_proprio):
                enviados += 1
        else:
            # Com por_hora: so o sticker (sem texto); o placar vem na imagem da hora.
            if manda_vip and enviar_foto(img, None if por_hora else caption, chat_id=chat_vip):
                enviados += 1
            if manda_gratis:
                # So manda se esse sinal entrou numa lista do gratis.
                _chama("gratis_resultado", par, entrada, direcao, res, etapa, img, caption)

            # Libera o robo para o proximo sinal.
            _chama("encerrar", par, entrada)

            # 3o LOSS do dia? Avisa a pausa grande no grupo.
            if res == "LOSS":
                _chama("avisar_pausa")

        print("MT4: resultado", indicador, par, direcao, _hora(entrada), res, "->", enviados, "grupo(s)")
        return jsonify({"ok": True, "enviado_para": enviados})

    return bp
