"""O que cada nó aplicou, na ordem dele, e o cenário "COMMIT atrasado".

Como o ISS (sndeliver.go no Go): o nó aplica os SNs dos seus grupos juntos, em ordem, e espera
o SN que falta. A cross-op é aplicada na maior posição entre os grupos que ela toca; cada grupo
avisa os outros da posição da sua cópia (SN_POS). Isso dá ordem total global.
"""

from mirbftview.protocol.types import Message, MsgType, Phase

KEY = "commit_atrasado"
HELD_MAX = 4      # COMMITs retidos até liberar mesmo sem ninguém esperando
HELD_ROUNDS = 8   # rodadas que o COMMIT fica retido depois de o nó começar a esperar


def _par(st):
    """Dois grupos de dados com ao menos dois nós em comum."""
    data = [g for g in st.groups if g.id != 0]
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
             "payload": m.get("payload") or "", "cross": bool(m.get("cross")),
             "touched": list(m.get("touched") or [req.group_id]), "round": st.round_count,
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
    """Estado de entrega do nó: próximo SN de cada grupo, itens prontos, cross-ops em aberto."""
    d = st.node_dec.get(nid)
    if d is None:
        em = st.epoch_mgr
        groups = [g for g in st.nodes[nid].groups if g != 0]
        d = st.node_dec[nid] = {"next": {g: em._data_group_index.get(g, 0) for g in groups},
                                "ready": [], "known": {}, "copies": {}, "open": {},
                                "done": set(), "wait": "", "pend": {}, "since": {},
                                "resent": set()}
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
    """OnDecided (sndeliver.go): single-group fica pronto; cross-op guarda a posição e o nó
    avisa os membros dos outros grupos tocados (SN_POS)."""
    d = _nd(st, nid)
    for e in lote:
        pos = (e["sn"], e["idx"])
        if not e["cross"]:
            d["ready"].append((pos, e))
            continue
        lab = e["label"]
        if lab in d["done"] or gid in d["copies"].setdefault(lab, {}):
            continue
        d["known"].setdefault(lab, {}).setdefault(gid, pos)
        d["copies"][lab][gid] = e
        d["open"][lab] = e["touched"]
        d["since"].setdefault(lab, st.tick_count)
        _send_pos(st, nid, gid, sn, e)
        _close(d, lab)
    d["next"][gid] = sn + st.epoch_mgr.sn_stride


def _close(d, lab):
    """Com todas as posições e as cópias dos grupos do nó, a cross-op fica pronta na maior."""
    touched = d["open"][lab]
    known = d["known"].get(lab, {})
    if any(g not in known for g in touched):
        return
    if any(g in d["next"] and g not in d["copies"].get(lab, {}) for g in touched):
        return
    final = max(known[g] for g in touched)
    e = next(iter(d["copies"][lab].values()))
    d["ready"].append((final, dict(e, sn=final[0], group=e["group"])))
    del d["open"][lab]


def _drain(st, nid):
    d = _nd(st, nid)
    f_sn = min(d["next"].values())
    limit = (f_sn, 0)
    why = "espera SN %d de G%d" % (f_sn, min(g for g, s in d["next"].items() if s == f_sn))
    for lab, touched in d["open"].items():
        lb = (0, 0)
        for g in touched:
            p = d["known"].get(lab, {}).get(g)
            if p is None and g in d["next"]:
                p = (d["next"][g], 0)
            if p is not None and p > lb:
                lb = p
        if lb < limit:
            limit = lb
            falta = [g for g in touched if g not in d["known"].get(lab, {})]
            why = f"espera a posição de {lab} em G{falta[0]}" if falta else why
    d["ready"].sort(key=lambda t: t[0])
    log = st.node_log.setdefault(nid, [])
    saem = []
    while d["ready"] and d["ready"][0][0] < limit:
        _, e = d["ready"].pop(0)
        if e["cross"]:
            d["done"].add(e["label"])
        log.append(dict(e, round=st.round_count))
        saem += _delivered(st, nid, d, e)
    d["wait"] = why if d["ready"] else ""
    _notify(st, nid, saem)


def _delivered(st, nid, d, e):
    """deliverGroup (Go): cada réplica aplica no estado do grupo e avisa o proxy. Pedidos da API
    são avisados por qualquer réplica; os do benchmark, só pelo líder do SN. Na cross-op, cada
    grupo aplica a sua parte; o proxy responde na primeira notificação."""
    from mirbftview.engine.phases import _apply_committed_payload
    copias = d["copies"].get(e["label"], {}) if e["cross"] else {e["group"]: e}
    out = []
    for g, c in sorted(copias.items()):
        api = c["payload"].startswith("API")
        chave = (c["label"], g)
        if api and chave not in st.kv_applied:
            # O simulador guarda um estado por grupo: aplica na primeira réplica que entrega.
            st.kv_applied[chave] = _apply_committed_payload(st, g, c["payload"])
        if c.get("client_id") is None or (not api and c.get("leader") != nid):
            continue
        if st.proxy.notify_commit(c["client_id"], c["client_sn"]) is not None:
            st.pending_info.pop((c["client_id"], c["client_sn"]), None)
            out.append(dict(c, group=g, result=st.kv_applied.get(chave)))
    return out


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


def _send_pos(st, nid, gid, sn, e):
    """sendSNPos: todo nó que decide a cópia avisa a posição aos membros dos outros grupos
    tocados (os do próprio grupo já sabem pelo log)."""
    alvo = sorted({n for g in e["touched"] if g != gid
                   for n in st.groups[g].members} - set(st.groups[gid].members) - {nid})
    for n in alvo:
        if n in st.down_nodes:
            continue
        st.extra_messages.append(Message(
            MsgType.SN_POS, nid, n, label=f"POS {e['label']} G{gid} SN{sn}",
            detail=f"cross-op {e['label']} ficou no SN {sn} de G{gid}",
            sn=sn, color="#7FD1FF",
            on_arrive=(lambda st_, n=n, lab=e["label"], g=gid, p=(e["sn"], e["idx"]),
                       t=e["touched"]: _pos_arrived(st_, n, lab, g, p, t))))


def behind(st, nid, gid):
    """Behind (sndeliver.go): o grupo gid está mais de uma janela atrás de outro grupo do nó."""
    d = st.node_dec.get(nid)
    if d is None or gid not in d["next"]:
        return False
    lim = st.epoch_mgr.sn_stride * max(int(st.max_in_flight), 1)
    nx = d["next"][gid]
    return any(o - nx > lim for o in d["next"].values())


def _resend(st):
    """resendLoop: cross-op decidida aqui que, depois de um prazo, ainda não tem a posição de
    algum grupo tocado é reenviada a ele (a cópia pode ter se perdido com o proxy). Quem reenvia
    é o líder do SN da cópia; os outros só depois do dobro do prazo."""
    from mirbftview.engine.phases import TICKS_PER_SEC, bucket_add
    after = max(TICKS_PER_SEC, 10 * st.batch_timeout_ticks)
    for nid, d in st.node_dec.items():
        if nid in st.down_nodes:
            continue
        for lab, touched in list(d["open"].items()):
            copias = d["copies"].get(lab, {})
            idade = st.tick_count - d["since"].get(lab, st.tick_count)
            if lab in d["resent"] or not copias or idade < after:
                continue
            lider = any(c.get("leader") == nid for c in copias.values())
            if not lider and idade < 2 * after:
                continue
            d["resent"].add(lab)
            e = next(iter(copias.values()))
            meta = {"color": e["color"], "client_id": e["client_id"], "client_sn": e["client_sn"],
                    "proxy": e["proxy"], "cross": True, "touched": list(touched),
                    "payload": e["payload"]}
            for g in touched:
                if g in d["known"].get(lab, {}):
                    continue
                b = st.epoch_mgr.get_request_bucket(e["client_id"], e["client_sn"], g)
                st.log_event(Phase.BUCKET_ASSIGN, "Reenvio de copia",
                             f"Node {nid}: {lab} sem posicao de G{g} depois do prazo;\n"
                             f"reenvia a copia a G{g}", "orange")
                for n in st.groups[g].members:
                    if n in st.down_nodes:
                        continue
                    st.extra_messages.append(Message(
                        MsgType.CLIENT_REQUEST, nid, n, label=f"REENVIO {lab} G{g}",
                        detail=f"GroupForward group=G{g} (reenvio)", color="#FFB020",
                        on_arrive=(lambda st_, n=n, bb=b, l=lab, m=meta: bucket_add(st_, n, bb, l, m))))


def _pos_arrived(st, nid, lab, gid, pos, touched):
    d = _nd(st, nid)
    if lab in d["done"] or gid in d["known"].get(lab, {}):
        return
    d["known"].setdefault(lab, {})[gid] = pos
    d["open"].setdefault(lab, touched)
    _close(d, lab)
    _drain(st, nid)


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
    """Uma rodada: reenvio de cópias sem posição, COMMITs retidos do cenário e o próximo comando."""
    _resend(st)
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


def inversions(st, nid):
    """{outro nó: [(a, b), ...]}: pares que nid aplicou como a, b e o outro como b, a."""
    def seq(n):
        pos = {}
        for i, e in enumerate(st.node_log.get(n, [])):
            pos[e["label"]] = (i, e)          # cross-op em dois grupos do nó: vale a última
        return [e for _, e in sorted(pos.values(), key=lambda t: t[0])]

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
