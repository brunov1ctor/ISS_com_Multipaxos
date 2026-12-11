"""O que cada nó aplicou, na ordem dele, e o cenário "COMMIT atrasado".

Como o ISS (sndeliver.go no Go): o nó aplica os SNs dos seus grupos juntos, em ordem, e espera
o SN que falta. Cada pedido vai a um único grupo e sai no SN em que esse grupo o decidiu.
"""

from mirbftview.protocol.types import Message, MsgType, Phase

KEY = "commit_atrasado"
HELD_MAX = 4      # COMMITs retidos até liberar mesmo sem ninguém esperando
HELD_ROUNDS = 8   # rodadas que o COMMIT fica retido depois de o nó começar a esperar


def _par(st):
    """Dois grupos de dados com ao menos dois nós em comum."""
    data = list(st.groups)
    for i, g in enumerate(data):
        for h in data[i + 1:]:
            if len(set(g.members) & set(h.members)) >= 2:
                return g, h
    return None, None


def commit_targets(st, req, members):
    """Membros que recebem o COMMIT agora (tira o nó atrasado pelo cenário)."""
    if st.scenarios.get(KEY, False) and KEY not in st.scen_done and req.members:
        g, h = _par(st)
        if h is not None and req.group_id == h.id:
            late = [n for n in h.members if n in g.members and n != req.leader and n not in st.down_nodes]
            if late:
                st.scen_done.add(KEY)
                st.node_held[(late[-1], h.id)] = {"round": st.round_count, "leader": req.leader,
                                                  "queue": [], "sent": False}
                st.log_event(Phase.COMMIT, "Cenario: COMMIT atrasado",
                             f"O COMMIT de G{h.id} SN={req.sn} demora a chegar ao Node {late[-1]}.\n"
                             f"O quorum ja existe: o grupo decide e responde normalmente.", "orange")
    return [n for n in members if (n, req.group_id) not in st.node_held]


def apply(st, req):
    """Cada membro do grupo recebe a decisão (ou a guarda, se o COMMIT dele está atrasado).
    Aplicar e responder só acontecem na entrega, em ordem de SN (_drain)."""
    from mirbftview.engine.phases import bucket_remove
    lote = [{"sn": req.sn, "idx": i, "group": req.group_id, "label": m["label"],
             "payload": m.get("payload") or "", "round": st.round_count,
             "leader": req.leader, "client_id": m.get("client_id"), "client_sn": m.get("client_sn"),
             "proxy": m.get("proxy"), "color": m.get("color", "")}
            for i, m in enumerate(req.members)]
    for nid in st.groups[req.group_id].members:
        if nid in st.down_nodes:
            continue
        held = st.node_held.get((nid, req.group_id))
        if held is not None:
            # Só a aplicação atrasa; a cópia sai do bucket para o nó não a propor de novo.
            bucket_remove(st, nid, list(getattr(req, "_batch_items", [])))
            held["queue"].append((req.sn, [dict(e) for e in lote]))
            continue
        _decide(st, nid, req.group_id, req.sn, [dict(e) for e in lote])


# ── Entrega por SN ─────────────────────────────────────────────────────────

def _nd(st, nid):
    """Estado de entrega do nó: próximo SN de cada grupo e itens prontos."""
    d = st.node_dec.get(nid)
    if d is None:
        em = st.epoch_mgr
        groups = list(st.nodes[nid].groups)
        d = st.node_dec[nid] = {"next": {g: em._data_group_index.get(g, 0) for g in groups},
                                "ready": [], "wait": "", "pend": {}}
    return d


def _decide(st, nid, gid, sn, lote):
    """O log entrega os SNs de cada grupo em ordem: decisão adiantada (janela de SNs) espera."""
    d = _nd(st, nid)
    if gid not in d["next"] or sn < d["next"][gid]:
        return
    pend = d["pend"].setdefault(gid, {})
    pend[sn] = lote
    while d["next"][gid] in pend:
        s = d["next"][gid]
        _decide_one(st, nid, gid, s, pend.pop(s))
    _drain(st, nid)


def _decide_one(st, nid, gid, sn, lote):
    """OnDecided (sndeliver.go): os pedidos do lote ficam prontos na posição (SN, índice)."""
    d = _nd(st, nid)
    for e in lote:
        d["ready"].append(((e["sn"], e["idx"]), e))
    d["next"][gid] = sn + st.epoch_mgr.sn_stride


def _drain(st, nid):
    """Entrega, em ordem, tudo abaixo da fronteira (menor SN ainda não decidido dos grupos do nó)."""
    d = _nd(st, nid)
    f_sn = min(d["next"].values())
    limit = (f_sn, 0)
    why = "espera SN %d de G%d" % (f_sn, min(g for g, s in d["next"].items() if s == f_sn))
    d["ready"].sort(key=lambda t: t[0])
    log = st.node_log.setdefault(nid, [])
    saem = []
    while d["ready"] and d["ready"][0][0] < limit:
        _, e = d["ready"].pop(0)
        log.append(dict(e, round=st.round_count))
        r = _delivered(st, nid, e)
        if r:
            saem.append(r)
    d["wait"] = why if d["ready"] else ""
    _notify(st, nid, saem)


def _delivered(st, nid, e):
    """deliverGroup (Go): a réplica aplica no estado do grupo e avisa o proxy. Pedidos da API
    são avisados por qualquer réplica; os do benchmark, só pelo líder do SN."""
    from mirbftview.engine.phases import _apply_committed_payload
    api = e["payload"].startswith("API")
    chave = (e["label"], e["group"])
    if api and chave not in st.kv_applied:
        # O simulador guarda um estado por grupo: aplica na primeira réplica que entrega.
        st.kv_applied[chave] = _apply_committed_payload(st, e["group"], e["payload"])
    if e.get("client_id") is None or (not api and e.get("leader") != nid):
        return None
    if st.proxy.notify_commit(e["client_id"], e["client_sn"]) is None:
        return None
    st.pending_info.pop((e["client_id"], e["client_sn"]), None)
    return dict(e, result=st.kv_applied.get(chave))


def _notify(st, nid, itens):
    """Uma COMMIT_NOTIFY_BATCH por proxy; a resposta ao cliente sai quando ela chega."""
    by_proxy = {}
    for c in itens:
        by_proxy.setdefault(c["proxy"], []).append(c)
    for proxy, cs in by_proxy.items():
        resp = [Message(
            MsgType.COMMIT_NOTIFY, proxy, c["client_id"], from_is_client=False, to_is_client=True,
            label=f"RESPONSE {c['label']} sn={c['sn']}", detail=f"entregue no SN {c['sn']}",
            sn=c["sn"], color=c["color"],
            api_snapshot={"group_id": c["group"], "payload": c["payload"], "result": c["result"]},
        ) for c in cs]
        if proxy == nid:
            st.extra_messages.extend(resp)
        else:
            st.extra_messages.append(Message(
                MsgType.COMMIT_NOTIFY, nid, proxy, label=f"NOTIFY_BATCH n={len(cs)} sn={cs[0]['sn']}",
                detail="COMMIT_NOTIFY_BATCH (%s)" % ", ".join(c["label"] for c in cs),
                sn=cs[0]["sn"], color="#7CFC9A", then=resp))
        st.log_event(Phase.COMMIT_NOTIFY, "Entrega -> resposta",
                     f"Node {nid} entregou {', '.join(c['label'] for c in cs)} na ordem do SN\n"
                     f"e avisa o proxy Node {proxy}", "green")


def behind(st, nid, gid):
    """Behind (sndeliver.go): o grupo gid está mais de uma janela atrás de outro grupo do nó."""
    d = st.node_dec.get(nid)
    if d is None or gid not in d["next"]:
        return False
    lim = st.epoch_mgr.sn_stride * max(int(st.max_in_flight), 1)
    nx = d["next"][gid]
    return any(o - nx > lim for o in d["next"].values())


# ── Cenário ──────────────────────────────────────────────────────────────────────────────

def _arrived(st, nid, gid):
    held = st.node_held.pop((nid, gid), None)
    if held is None:
        return
    for sn, lote in held["queue"]:
        _decide(st, nid, gid, sn, lote)
    st.log_event(Phase.COMMIT, "COMMIT atrasado chegou",
                 f"Node {nid} aplica G{gid} SN={[sn for sn, _ in held['queue']]} so agora", "green")


def step(st):
    """Uma rodada: COMMITs retidos do cenário e o próximo comando."""
    msgs = []
    for (nid, gid), held in list(st.node_held.items()):
        if held["sent"] or not held["queue"]:
            continue
        # Libera algumas rodadas depois de o nó ter algo pronto esperando por este SN.
        d = st.node_dec.get(nid)
        sn = held["queue"][0][0]
        if d and any(p[0] > sn for p, _ in d["ready"]):
            held.setdefault("blocked", st.round_count)
        passou = "blocked" in held and st.round_count > held["blocked"] + HELD_ROUNDS
        if not passou and len(held["queue"]) < HELD_MAX:
            continue
        held["sent"] = True
        sn = held["queue"][0][0]
        msgs.append(Message(MsgType.COMMIT, held["leader"], nid, label=f"COMMIT sn={sn} (atrasado)",
                            detail=f"sn={sn} groupId={gid}", sn=sn, color="#FFB020",
                            on_arrive=(lambda st_, n=nid, g=gid: _arrived(st_, n, g))))
    return msgs + _comandos(st)


def _comandos(st):
    if not st.scenarios.get(KEY, False) or not st.prepared or st.order_demo > 2 or st.pending_info:
        return []
    g, h = _par(st)
    if g is None:
        return []
    from mirbftview.engine.tick import inject_client_command
    cmds = ([f"put {g.id} x 10", f"put {h.id} y 10"], [f"get {g.id} x"], [f"get {h.id} y"])[st.order_demo]
    st.order_demo += 1
    st.messages = []
    for c in cmds:
        inject_client_command(st, 0, c)
    msgs, st.messages = st.messages, []
    return msgs


# ── Cenário "Uma mensagem por vez" ──────────────────────────────────────────────────────────

KEY_1 = "single_request"


def _aberto(st, gid):
    """Menor SN do grupo ainda sem decisão."""
    from mirbftview.engine.tick import _DECIDED
    sns = [r.sn for r in st.active_requests
           if r.kind == "instance" and r.group_id == gid and r.phase not in _DECIDED]
    return min(sns) if sns else st.epoch_mgr.next_sn_for(gid)


def congelado(st, req):
    """Instância parada pelo cenário: só o SN do pedido anda (1 e 3), ou todos menos o grupo dele (2)."""
    iso = st.single_iso if st.scenarios.get(KEY_1, False) else None
    if not iso or req.kind != "instance":
        return False
    g, sn = iso
    return req.group_id == g if sn is None else (req.group_id, req.sn) != (g, sn)


def _single_envia(st, cmd, cli, g):
    from mirbftview.engine.tick import inject_client_command
    sn = _aberto(st, g)
    st.single_iso = (g, sn)
    st.messages = []
    inject_client_command(st, cli, cmd)
    msgs, st.messages = st.messages, []
    st.log_event(Phase.SCENARIO, "Uma mensagem por vez",
                 f"Cliente {cli} envia '{cmd}' (G{g}). So o SN {sn} de G{g} anda.", "accent")
    return msgs


def _single_comandos(st):
    """Dois comandos em G0: put no SN 0, os outros grupos avançam, get no SN seguinte de G0."""
    if not st.scenarios.get(KEY_1, False) or not st.prepared:
        return []
    import random
    if st.single_demo == 0 and not st.pending_info:
        g = st.groups[0].id   # o SN 0 é entregue sem esperar outro grupo
        k = random.choice("xyz")
        cli = random.choice(st.clients).id if st.clients else 0
        st.single_cmd = (g, k, cli)
        st.single_demo = 1
        return _single_envia(st, f"put {g} {k} {random.randint(1, 99)}", cli, g)
    if st.single_demo == 2:
        g, k, cli = st.single_cmd
        alvo = _aberto(st, g)
        if all(_aberto(st, h.id) > alvo for h in st.groups if h.id != g):
            st.single_demo = 3
            return _single_envia(st, f"get {g} {k}", cli, g)
    return []


def _resposta_no_ar(msgs):
    for m in msgs:
        if m.to_is_client:
            return True
        nxt = m.then if isinstance(m.then, list) else ([m.then] if m.then else [])
        if _resposta_no_ar(nxt):
            return True
    return False


def single_fim(st, msgs):
    """Resposta do 1º comando: os outros grupos avançam. Do 2º: fim, simulação pausada."""
    if st.single_demo not in (1, 3) or st.pending_info or _resposta_no_ar(msgs):
        return
    g = st.single_cmd[0]
    if st.single_demo == 1:
        st.single_demo = 2
        st.single_iso = (g, None)
        st.log_event(Phase.SCENARIO, "Uma mensagem por vez",
                     f"Resposta recebida. Agora G{g} para e os outros grupos decidem os seus SNs\n"
                     f"(lotes vazios), ate passarem do proximo SN de G{g}.", "accent")
        st.info_text = ("Os outros grupos avançam\n\n"
                        "A entrega é linear: o próximo SN deste grupo só é entregue\n"
                        "depois dos SNs menores dos outros grupos de cada nó.\n"
                        "Eles decidem lotes vazios (NOP) até passar dele.")
        return
    st.single_demo = 4
    st.single_iso = None
    st.paused = True
    st.log_event(Phase.SCENARIO, "Uma mensagem por vez",
                 "O cliente recebeu a segunda resposta. Fim do cenario: a simulacao fica parada ate desmarca-lo.", "accent")
    st.info_text = ("Fim do cenário\n\n"
                    "Os dois pedidos foram decididos em SNs seguidos do grupo,\n"
                    "entregues na ordem e respondidos ao cliente. Desmarque e\n"
                    "marque o cenário para recomeçar.")


def encerrado(st):
    """Cenário didático que já terminou: a simulação fica parada até desmarcá-lo."""
    return st.scenarios.get(KEY_1, False) and st.single_demo == 4


def inversions(st, nid):
    """{outro nó: [(a, b), ...]}: pares que nid aplicou como a, b e o outro como b, a."""
    def seq(n):
        return st.node_log.get(n, [])

    mine, out = seq(nid), {}
    for other in st.node_log:
        if other == nid:
            continue
        theirs = {e["label"]: i for i, e in enumerate(seq(other))}
        com = [e for e in mine if e["label"] in theirs]
        pares = [(a, b) for i, a in enumerate(com) for b in com[i + 1:]
                 if theirs[a["label"]] > theirs[b["label"]]]
        if pares:
            out[other] = pares
    return out
