"""Máquina de estados — executa cada fase do protocolo gerando mensagens."""

import hashlib
import random
import string

from mirbftview.protocol.types import (
    Phase, MsgType, Message, RequestInfo,
)
from mirbftview.protocol.batch import PendingRequest
from mirbftview.engine import node_log
from mirbftview.engine.state import SimState


BUCKET_ENTER_TICKS = 20   # animação de entrada de um pedido no bucket
BUCKET_LEAVE_TICKS = 34   # animação de saída (corte do batch)
TICKS_PER_SEC = 62        # 1 s simulado = 62 ticks (~16 ms cada) na velocidade 1x


def bubble_ttl(st, n_phases: float) -> int:
    """Vida de um balão em ticks, proporcional à duração de uma fase (na velocidade
    atual uma fase leva ~1/(velocidade*0.02) ticks): some depois de ~n fases, e não
    fica na tela por dezenas de fases."""
    return max(40, min(300, int(n_phases / max(st.speed * 0.02, 1e-3))))


def node_buckets(st, node_id):
    """Buckets do nó: lista por bucket com os labels dos pedidos, na ORDEM EM QUE
    CHEGARAM A ESSE NÓ (cada nó guarda os seus; podem diferir entre membros)."""
    lists = st.node_buckets.get(node_id)
    if lists is None or len(lists) != st.num_buckets:
        lists = [[] for _ in range(st.num_buckets)]
        st.node_buckets[node_id] = lists
    return lists


def bucket_add(st, node_id, bucket_id, label, meta):
    """AddDirectToBucket neste nó: a cópia do pedido entra no bucket LOCAL dele."""
    lists = node_buckets(st, node_id)
    if not (0 <= bucket_id < len(lists)) or label in lists[bucket_id]:
        return  # já existe (dedup por ClientId/ClientSn, como reqIndex no Go)
    lists[bucket_id].append(label)
    st.bucket_born[(node_id, bucket_id, label)] = st.tick_count
    st.bucket_meta.setdefault(label, dict(meta))
    st.visual_events.append({"type": "bucket_in", "bucket": bucket_id, "node": node_id, "ttl": 18})


def bucket_remove(st, node_id, items):
    """deliverCommit neste nó: RemoveCommittedFromBuckets (seguidor, se tiver a cópia).
    No líder o pedido já saiu no corte, então RemoveBatch não acha mais nada (no-op).
    items = [(bucket_id, label)]. Anima a saída de quem ainda tinha a cópia."""
    lists = node_buckets(st, node_id)
    for j, (bucket_id, label) in enumerate(items):
        if not (0 <= bucket_id < len(lists)):
            continue
        if label in lists[bucket_id]:
            lists[bucket_id].remove(label)
            meta = st.bucket_meta.get(label, {})
            st.bucket_leaving.append({"node": node_id, "bucket": bucket_id, "slot": j,
                                      "color": meta.get("color", ""), "born": st.tick_count})
        st.bucket_born.pop((node_id, bucket_id, label), None)
        if not any(label in c for cs in st.node_buckets.values() for c in cs):
            st.bucket_meta.pop(label, None)


def _cut_items(st, leader, gid):
    """CutBatch (bucketgroup.go) sobre os buckets DO LÍDER, sem timeout: corta o que houver.
    initCut = tamanho/nº de buckets (ou total/nº de buckets se há menos pedidos que o tamanho)
    de cada bucket, e depois completa em ordem de bucket. Os pedidos saem da lista do bucket
    do líder agora (removeNoLock)."""
    lists = node_buckets(st, leader)
    bids = st.epoch_mgr.buckets_of_group(gid)
    size = max(int(st.batch_size), 1)
    total = sum(len(lists[b]) for b in bids)
    if total == 0:
        return []
    init = size // len(bids) if size <= total else total // len(bids)
    batch = []
    for b in bids:
        batch += [(b, lists[b].pop(0)) for _ in range(min(init, len(lists[b])))]
    for b in bids:
        if len(batch) >= size:
            break
        batch += [(b, lists[b].pop(0)) for _ in range(min(size - len(batch), len(lists[b])))]
    return batch


def request_label(req):
    """Identificador único do pedido nos buckets: (ClientId, ClientSn)."""
    return f"c{req.client_id}#{req.client_sn}"


def new_instance(st, gid):
    """Nasce a instância seguinte do grupo: SN = próximo do grupo (g, g+nGrupos, ...),
    líder pela política (members[sn % n] ou members[0]); começa pelo PREPARE."""
    from mirbftview.qt.canvas._constants import MSG_COLOR_POOL
    group = st.groups[gid]
    sn = st.epoch_mgr.next_sn_for(gid)
    st.epoch_mgr.advance(gid)
    leader = st.epoch_mgr.leader_for_group(gid, sn)
    data_ids = [g.id for g in st.groups]
    color = MSG_COLOR_POOL[data_ids.index(gid) % len(MSG_COLOR_POOL)]
    inst = RequestInfo(kind="instance", group_id=gid, sn=sn, leader=leader, ballot=0,
                       quorum=len(group.members) // 2 + 1, phase=Phase.PREPARE,
                       color=color, touched_groups=[gid], batch_requests=0)
    inst._waiting = False
    inst._batch_items = []
    inst._wait_started = False   # o timer do CutBatch começa quando ele passa a esperar
    inst._wait_elapsed = 0.0     # ticks (ponderados pela velocidade) esperando pedidos
    inst._cut_reason = ""
    st.instances[gid] = inst
    st.active_requests.append(inst)
    hist = st.sn_history.setdefault(gid, [])
    hist.append({"sn": sn, "leader": leader, "born": st.tick_count, "inst": inst})
    if len(hist) > 60:
        del hist[:-60]
    return inst


def _queued(st, leader, bids):
    """Pedidos nos buckets do líder para os buckets do grupo."""
    lists = node_buckets(st, leader)
    return sum(len(lists[b]) for b in bids)


def try_cut(st, inst):
    """ProposeIfDue -> CutBatch (bucketgroup.go) com a instância preparada.

    O timer começa quando o CutBatch passa a esperar (logo após o PROMISE) e a espera acaba
    com o batch cheio (BatchSize) ou no timeout, cortando o que houver. Devolve True se cortou."""
    gid = inst.group_id
    bids = st.epoch_mgr.buckets_of_group(gid)
    size = max(int(st.batch_size), 1)
    singles = _queued(st, inst.leader, bids)

    if not inst._wait_started:
        inst._wait_started = True
        inst._wait_elapsed = 0.0

    reason = ""
    if singles >= size:
        reason = f"batch cheio ({singles}/{size})"
    elif inst._wait_elapsed >= st.batch_timeout_ticks:
        t = st.batch_timeout_ticks / TICKS_PER_SEC
        reason = (f"timeout de {t:.0f}s: corta o que houver" if singles
                  else f"timeout de {t:.0f}s sem pedidos: lote vazio")
    elif node_log.behind(st, inst.leader, gid):
        # Behind (sndeliver.go): o grupo ficou mais de uma janela atrás de outro grupo do
        # líder e segura a entrega por SN; CutBatch com espera 0.
        reason = f"G{gid} atrasado em relação aos outros grupos do Node {inst.leader}: corta já"
    nop = bool(reason) and not singles
    if not reason:
        st.messages = []   # waitForRequests: a instância só espera (contador no painel de SNs)
        return False

    items = [] if nop else _cut_items(st, inst.leader, gid)
    if not items and not nop:
        st.messages = []
        return False
    inst._cut_reason = reason

    inst._waiting = False
    inst._batch_items = items
    members = []
    for j, (b, l) in enumerate(items):
        m = dict(st.bucket_meta.get(l, {}))
        m["label"] = l
        m["bucket"] = b
        members.append(m)
        st.bucket_leaving.append({"node": inst.leader, "bucket": b, "slot": j,
                                  "color": m.get("color", ""), "born": st.tick_count})
        st.bucket_born.pop((inst.leader, b, l), None)
    inst.members = members
    inst.batch_requests = len(members)
    inst.batch_digest = hashlib.sha256(
        (f"{inst.sn}:{gid}:" + ",".join(l for _, l in items)).encode()).hexdigest()[:12]

    for b in sorted({b for b, _ in items}):
        st.visual_events.append({"type": "batch_cut", "bucket": b, "node": inst.leader, "ttl": 20})
    if items:
        st.bucket_bubbles[items[0][0]] = {
            "text": (f"CutBatch()\n{len(items)} pedido(s)"
                     + f"\ndigest={inst.batch_digest[:6]}"
                     + f"\n{reason}"),
            "color": "green", "ttl": bubble_ttl(st, 1.5), "node": inst.leader}

    st.phase = Phase.BATCH_CUT
    st.log_event(Phase.BATCH_CUT, "CutBatch",
                 f"G{gid} | Lider Node {inst.leader} | SN={inst.sn}\n"
                 f"Batch: {len(items)} pedido(s)\n"
                 f"Buckets usados: {sorted({b for b, _ in items})}\n"
                 f"Pedidos: {', '.join(l for _, l in items)}\n"
                 f"Digest: {inst.batch_digest}",
                 "gold")
    st.info_text = (
        f"CutBatch — o líder junta os pedidos\n\n"
        f"Node {inst.leader} (líder de G{gid}, SN={inst.sn}) cortou\n"
        f"{len(items)} pedido(s) dos buckets {bids} do grupo:\n"
        + "em ordem de bucket.\n\n"
        f"Os pedidos saíram dos buckets do líder agora; nos\n"
        f"seguidores a cópia só sai quando o COMMIT chegar.\n\n"
        f"Motivo do corte: {reason}"
    )
    st.messages = [Message(
        MsgType.CLIENT_REQUEST, inst.leader, inst.leader,
        label=f"CutBatch n={len(items)} d={inst.batch_digest[:6]}",
        detail=f"size={len(items)}",
    )]
    return True


def resurrect_batch(st, inst, why):
    """Batch.Resurrect: os pedidos cortados voltam ao INÍCIO dos buckets do líder e a
    instância segue com um batch vazio (NOP); serão cortados pela instância seguinte."""
    lists = node_buckets(st, inst.leader)
    for b, l in reversed(inst._batch_items):
        if l not in lists[b]:
            lists[b].insert(0, l)
            st.bucket_born[(inst.leader, b, l)] = st.tick_count
        if l not in st.bucket_meta:
            st.bucket_meta[l] = next((dict(m) for m in inst.members if m.get("label") == l), {})
    n = len(inst._batch_items)
    inst._batch_items = []
    inst.members = []
    inst.batch_requests = 0
    st.log_event(Phase.ACCEPT, "Batch RESURRECT",
                 f"G{inst.group_id} SN={inst.sn}: {why}\n"
                 f"{n} pedido(s) voltam ao inicio dos buckets do lider\n"
                 f"A instancia segue com batch vazio (NOP)", "orange")
    st.info_text = (
        f"RESURRECT — {why}\n\n"
        f"Os {n} pedido(s) cortados voltam ao INÍCIO dos\n"
        f"buckets do líder (Batch.Resurrect) e serão\n"
        f"propostos por outra instância. Esta posição do log\n"
        f"é preenchida com um valor vazio (NOP)."
    )


def phase_client_send(st: SimState):
    """Gera nova request e envia ao proxy."""
    client = random.choice(st.clients)
    st.client_sn += 1

    payload = ''.join(random.choices(string.ascii_uppercase + string.digits, k=12))
    payload_hash = hashlib.sha256(payload.encode()).hexdigest()[:16]

    group_id = random.choice([g.id for g in st.groups])
    group = st.groups[group_id] if group_id < len(st.groups) else st.groups[0]
    quorum = len(group.members) // 2 + 1

    # Lider da PROXIMA posicao do log deste grupo (multipaxosinstance.go:606:
    # i.leader = i.members[i.sn % n] — fixo pelo SN, nao muda com epoch/policy).
    leader = st.epoch_mgr.leader_for_group(group_id)

    # Bucket assignment (interno, para visualizacao do painel de buckets)
    bucket_id = st.epoch_mgr.get_request_bucket(client.id, st.client_sn, group_id)

    # Proxy = no que recebe do cliente: rodizio por ClientSn entre TODOS os nos
    # (guessTargetOrderers real), pode ser de fora do grupo.
    proxy_node = st.proxy.pick_proxy(st.client_sn, [n.id for n in st.nodes if n.id not in st.down_nodes])

    st.current_request = RequestInfo(
        client_id=client.id,
        client_sn=st.client_sn,
        payload=payload,
        payload_hash=payload_hash,
        bucket_id=bucket_id,
        group_id=group_id,
        sn=0,  # será atribuído quando o batch for proposto (phase_batch_cut)
        leader=leader,
        ballot=0,
        quorum=quorum,
        touched_groups=[group_id],
        proxy_node=proxy_node,
    )

    # Registra proxy
    st.proxy.register_request(client.id, st.client_sn, proxy_node)

    st.phase = Phase.CLIENT_SEND
    st.log_event(Phase.CLIENT_SEND, "Cliente envia request",
                 f"{client.name} -> Node {proxy_node} (proxy)\n"
                 f"Payload: \"{payload}\" | Hash: {payload_hash[:8]}\n"
                 f"Grupo: G{group_id} membros={group.members}\n"
                 f"Lider do grupo: Node {leader}",
                 "orange")

    st.info_text = (
        f"Um cliente enviou um pedido!\n\n"
        f"Imagine que {client.name} é um usuário enviando\n"
        f"uma transação para o sistema.\n\n"
        f"O pedido vai para o Node {proxy_node} (o 'carteiro'\n"
        f"que recebe e encaminha ao responsável).\n\n"
        f"O pedido vai para um único grupo (G{group_id}).\n\n"
        f"─── Detalhes técnicos ───\n"
        f"Payload: \"{payload}\" | Hash: {payload_hash[:8]}\n"
        f"Grupo G{group_id} membros={group.members} | Líder: Node {leader}"
    )

    st.messages = [Message(
        MsgType.CLIENT_REQUEST, client.id, proxy_node,
        from_is_client=True,
        label=f"REQ h={payload_hash[:8]}",
        detail=f"Payload=\"{payload}\"",
        sn=0,
        batch_digest="",
    )]


def phase_bucket_assign(st: SimState):
    """O proxy encaminha o pedido a TODOS os membros do grupo; cada membro faz
    AddDirectToBucket no SEU bucket quando a cópia chega. Depois o pedido só espera nos
    buckets: quem o leva para um batch é a instância do grupo (try_cut)."""
    req = st.current_request
    label = request_label(req)
    src = req.proxy_node
    dest_groups = [req.group_id]
    bucket_of = {gid: st.epoch_mgr.get_request_bucket(req.client_id, req.client_sn, gid)
                 for gid in dest_groups}
    meta = {"color": req.color, "client_id": req.client_id, "client_sn": req.client_sn,
            "proxy": src, "payload": req.payload}

    group = st.groups[req.group_id]
    inst = st.instances.get(req.group_id)
    st.phase = Phase.BUCKET_ASSIGN
    st.log_event(Phase.BUCKET_ASSIGN, "Bucket Assignment",
                 f"{label} -> " + ", ".join(f"G{g}:B{bucket_of[g]}" for g in dest_groups) + "\n"
                 f"  b = posicao do grupo + nGrupos*((clienteId + clienteSn) mod nBucketsDoGrupo)\n"
                 f"  Cada membro coloca a copia no SEU bucket ao receber a mensagem\n"
                 + (f"  Instancia atual de G{req.group_id}: SN={inst.sn} lider Node {inst.leader}\n"
                    if inst else ""),
                 "gold")
    st.info_text = (
        f"O pedido entra nos buckets\n\n"
        f"O proxy (Node {src}) envia a cópia a TODOS os membros do\n"
        f"grupo G{req.group_id}: {group.members}\n"
        f"(sendToGroup/GroupForward). Cada um faz AddDirectToBucket\n"
        f"no SEU bucket local quando a mensagem chega.\n\n"
        f"─── Qual bucket? ───\n"
        f"b = posição do grupo + nGrupos × ((clienteId + clienteSn) mod nB)\n"
        f"= G{req.group_id} → B{bucket_of[req.group_id]}\n\n"
        f"Depois disso o pedido só ESPERA no bucket. Quem o leva para\n"
        f"um batch é o líder da instância do grupo, quando ela estiver\n"
        f"preparada (PREPARE/PROMISE) e cortar (CutBatch)."
    )

    st.messages = []
    for gid in dest_groups:
        gmembers = st.groups[gid].members
        b = bucket_of[gid]
        for nid in gmembers:
            if nid == src:
                # O proxy que também é membro do grupo insere localmente (sem mensagem).
                bucket_add(st, nid, b, label, meta)
                continue
            st.messages.append(Message(
                MsgType.CLIENT_REQUEST, src, nid,
                label=f"FWD G{gid} h={req.payload_hash[:6]}",
                detail=f"GroupForward group=G{gid}",
                on_arrive=(lambda st_, n=nid, bb=b, l=label, m=meta: bucket_add(st_, n, bb, l, m)),
            ))
    if not st.messages:
        st.messages = [Message(
            MsgType.CLIENT_REQUEST, src, src,
            label=f"AddDirectToBucket B{bucket_of[req.group_id]}",
            detail="local insert",
        )]


def phase_prepare(st: SimState):
    """PREPARE — Fase 1a do MultiPaxos."""
    req = st.current_request
    group = st.groups[req.group_id] if req.group_id < len(st.groups) else st.groups[0]

    st.phase = Phase.PREPARE
    st.log_event(Phase.PREPARE, "PREPARE (Fase 1a)",
                 f"Lider Node {req.leader} | SN={req.sn} | Ballot={req.ballot}\n"
                 f"Grupo G{req.group_id} membros={group.members}\n"
                 f"Quorum: {req.quorum}/{len(group.members)}",
                 "phase_prepare")

    st.info_text = (
        f"PREPARE (Fase 1a) — O líder pede permissão\n\n"
        f"Node {req.leader} envia MPxPrepare ao grupo:\n"
        f"\"Aceitem-me como coordenador para SN={req.sn}\n"
        f"com ballot={req.ballot}\"\n\n"
        f"Precisa que a MAIORIA concorde ({req.quorum} de\n"
        f"{len(group.members)} membros) — isso é o 'quorum'.\n\n"
        f"No código real, TODA instância (cada SN) tem o seu\n"
        f"PREPARE: o líder o envia ao criar a instância\n"
        f"(SetMembers), e só depois pode cortar o batch.\n\n"
        f"─── Detalhes (MPxPrepare) ───\n"
        f"Ballot={req.ballot} | GroupId={req.group_id} | Membros: {group.members}"
    )

    st.messages = [Message(
        MsgType.PREPARE, req.leader, nid,
        label=f"PREPARE b={req.ballot} g={req.group_id}",
        detail=f"sn={req.sn} ballot={req.ballot} groupId={req.group_id}",
        sn=req.sn,
        ballot=req.ballot,
        batch_digest=req.batch_digest,
    ) for nid in group.members if nid != req.leader]


def phase_promise(st: SimState):
    """PROMISE — Fase 1b."""
    req = st.current_request
    group = st.groups[req.group_id] if req.group_id < len(st.groups) else st.groups[0]
    req.promises_received = len([n for n in group.members if n not in st.down_nodes])

    st.phase = Phase.PROMISE
    st.log_event(Phase.PROMISE, "PROMISE (Fase 1b)",
                 f"Promises: {req.promises_received}/{req.quorum} QUORUM\n"
                 f"Ballot={req.ballot} aceito",
                 "phase_promise")

    st.info_text = (
        f"PROMISE (Fase 1b) — O grupo concorda\n\n"
        f"Os membros responderam com MPxPromise:\n"
        f"\"Prometemos não aceitar ballot < {req.ballot}.\"\n\n"
        f"Respostas: {req.promises_received} de {req.quorum} necessárias ✓\n\n"
        f"Quando quorum atingido, líder marca prepared=true\n"
        f"e chama ProposeIfDue() → CutBatch → ACCEPT.\n\n"
        f"─── Detalhes (MPxPromise) ───\n"
        f"Ballot={req.ballot} | Ok=true | GroupId={req.group_id}\n"
        f"Members={group.members}"
    )

    st.messages = [Message(
        MsgType.PROMISE, nid, req.leader,
        label=f"PROMISE b={req.ballot} ok",
        detail=f"ballot={req.ballot} groupId={req.group_id}",
        sn=req.sn,
        ballot=req.ballot,
    ) for nid in group.members if nid != req.leader]


def phase_accept(st: SimState):
    """ACCEPT — Fase 2a (proposta do batch)."""
    req = st.current_request
    group = st.groups[req.group_id] if req.group_id < len(st.groups) else st.groups[0]

    st.phase = Phase.ACCEPT
    st.log_event(Phase.ACCEPT, "ACCEPT (Fase 2a)",
                 f"Lider propoe batch digest={req.batch_digest}\n"
                 f"SN={req.sn} | Ballot={req.ballot} | G{req.group_id}",
                 "phase_accept")

    st.info_text = (
        f"ACCEPT (Fase 2a) — O líder propõe o batch\n\n"
        f"Node {req.leader} envia MPxAccept com o batch:\n"
        f"\"Registrem o pacote '{req.batch_digest[:6]}...'\n"
        f"na posição SN={req.sn} com ballot={req.ballot}.\"\n\n"
        f"O ACCEPT leva o batch cortado do BucketGroup\n"
        f"({req.batch_requests} pedido(s), digest {req.batch_digest[:6]}).\n\n"
        f"─── Detalhes (MPxAccept) ───\n"
        f"Ballot={req.ballot} | Batch.digest={req.batch_digest}\n"
        f"GroupId={req.group_id} | SN={req.sn}"
    )

    st.messages = [Message(
        MsgType.ACCEPT, req.leader, nid,
        label=f"ACCEPT sn={req.sn} b={req.ballot}",
        detail=f"batch={req.batch_digest[:8]} groupId={req.group_id}",
        sn=req.sn,
        ballot=req.ballot,
        batch_digest=req.batch_digest,
    ) for nid in group.members]


def phase_accepted(st: SimState):
    """ACCEPTED — Fase 2b."""
    req = st.current_request
    group = st.groups[req.group_id] if req.group_id < len(st.groups) else st.groups[0]
    req.accepted_received = len([n for n in group.members if n not in st.down_nodes])

    st.phase = Phase.ACCEPTED
    st.log_event(Phase.ACCEPTED, "ACCEPTED (Fase 2b)",
                 f"Accepted: {req.accepted_received}/{req.quorum} QUORUM\n"
                 f"SN={req.sn} confirmado",
                 "phase_accepted")

    st.info_text = (
        f"ACCEPTED (Fase 2b) — Quorum aceita!\n\n"
        f"Membros responderam com MPxAccepted:\n"
        f"{req.accepted_received} de {req.quorum} necessários ✓\n\n"
        f"Cada membro gravou: acceptedBallot={req.ballot},\n"
        f"lastDigest={req.batch_digest[:8]}\n\n"
        f"No código real (onAccepted), quando acceptCount\n"
        f">= quorum, o líder emite COMMIT e chama\n"
        f"onCommit → deliverCommit.\n\n"
        f"─── Detalhes (MPxAccepted) ───\n"
        f"Ballot={req.ballot} | Ok=true | GroupId={req.group_id}"
    )

    st.messages = [Message(
        MsgType.ACCEPTED, nid, req.leader,
        label=f"ACCEPTED b={req.ballot} ok",
        detail=f"sn={req.sn} groupId={req.group_id}",
        sn=req.sn,
        ballot=req.ballot,
        batch_digest=req.batch_digest,
    ) for nid in group.members if nid != req.leader]


def phase_commit(st: SimState):
    """COMMIT — consenso atingido."""
    req = st.current_request
    group = st.groups[req.group_id] if req.group_id < len(st.groups) else st.groups[0]

    st.visual_events.append({"type": "commit", "sn": req.sn, "leader": req.leader, "ttl": 22})

    st.phase = Phase.COMMIT
    st.log_event(Phase.COMMIT, "COMMIT",
                 f"G{req.group_id} SN={req.sn} committed ({req.batch_requests} pedido(s))\n"
                 f"Total: {st.committed}",
                 "phase_commit")

    st.info_text = (
        f"COMMIT — Decisão final!\n\n"
        f"Líder emite MPxCommit com digest do batch.\n"
        f"Cada membro chama onCommit → deliverCommit:\n"
        f"• Seguidores tiram o batch do bucket (RemoveCommittedFromBuckets);\n"
        f"  no líder os pedidos já saíram no corte\n"
        f"• Anuncia ao announcer (log.Entry)\n"
        f"• Cada nó aplica na ordem de SN dos seus grupos\n\n"
        f"Total de decisões: {st.committed}\n\n"
        f"─── Detalhes (MPxCommit) ───\n"
        f"Digest={req.batch_digest[:8]} | GroupId={req.group_id}\n"
        f"SN={req.sn} | {req.batch_requests} pedido(s)"
    )

    items = list(getattr(req, "_batch_items", []))
    st.messages = [Message(
        MsgType.COMMIT, req.leader, nid,
        label=f"COMMIT d={req.batch_digest[:6]}",
        detail=f"sn={req.sn} groupId={req.group_id}",
        sn=req.sn,
        ballot=req.ballot,
        batch_digest=req.batch_digest,
        # deliverCommit em cada membro: sai do bucket local dele quando o COMMIT chega
        on_arrive=(lambda st_, n=nid, its=items: bucket_remove(st_, n, its)),
    ) for nid in node_log.commit_targets(st, req, group.members)]


def _apply_committed_payload(st: SimState, group_id: int, payload: str):
    """Aplica um payload entregue no estado do grupo (ApplyBatch no Go), chamado na entrega
    em ordem de SN (node_log._delivered). Devolve o resultado para a resposta: se a chave
    existia (APIDELETE) ou o valor lido (APIGET)."""
    parts = payload.split(maxsplit=2)
    if not parts:
        return None
    verb = parts[0]
    kv = st.group_kv.setdefault(group_id, {})
    if verb == "APIPUT" and len(parts) == 3:
        kv[parts[1]] = parts[2]
    elif verb == "APIDELETE" and len(parts) == 2:
        existed = parts[1] in kv
        kv.pop(parts[1], None)  # idempotente -- apagar chave ausente não é erro
        return existed
    elif verb == "APIGET" and len(parts) == 2:
        return kv.get(parts[1])   # valor lido na entrega (None = não existe)
    return None


def phase_commit_notify(st: SimState):
    """Depois do COMMIT: o lote entra no log de cada membro. Aplicar e responder ao cliente só
    acontecem quando o nó entrega o SN na ordem linear (node_log._drain), como no Go."""
    req = st.current_request
    leader = req.leader
    members = list(req.members)
    node_log.apply(st, req)
    if members:
        st.committed += 1
        st.group_commit_count[req.group_id] = st.group_commit_count.get(req.group_id, 0) + 1

    st.commit_history.append({
        "sn": req.sn,
        "leader": leader,
        "checkpoint_idx": st.checkpoints_done,
        "hash": req.batch_digest[:6],
        "group": req.group_id,
        "color": (members[0].get("color") if members else req.color) or req.color,
        "n": len(members),
        "items": [{"label": m["label"],
                   "color": m.get("color", ""), "payload": m.get("payload") or ""} for m in members],
    })
    if len(st.commit_history) > 400:
        st.commit_history = st.commit_history[-400:]

    st.phase = Phase.COMMIT_NOTIFY
    st.log_event(Phase.COMMIT_NOTIFY, "Decidido -> log",
                 f"G{req.group_id} SN={req.sn}: {len(members)} pedido(s) "
                 f"({', '.join(m['label'] for m in members) or '⊥ NOP'}) entram no log dos membros.\n"
                 f"A resposta sai quando o lider entregar o SN na ordem.",
                 "green")
    st.info_text = (
        "Decidido — entra no log\n\n"
        f"Cada membro guarda o lote de G{req.group_id} SN={req.sn} e entrega\n"
        "os SNs dos seus grupos em ordem crescente. So na entrega\n"
        "o pedido e aplicado e o lider do SN avisa o proxy\n"
        "(COMMIT_NOTIFY_BATCH), que responde ao cliente."
    )
    st.messages = []


def phase_checkpoint(st: SimState):
    """Checkpoint POR GRUPO — sem broadcast entre todos os nós, sem round-trip de rede novo
    (fix de hoje em multipaxosorderer.go: recordGroupCommit/GroupCheckpointSN).

    O checkpoint do Manager clássico (log intercalado inteiro, confirmado por todo mundo) nunca
    estabiliza no MultiPaxosMulticast: cada nó só comita localmente os SNs dos grupos dos quais é
    membro, então nenhum nó completa o log inteiro sozinho. A correção conta o progresso
    LOCALMENTE, dentro de cada grupo: o próprio COMMIT do MultiPaxos (maioria de ACCEPTED) já é
    prova de durabilidade suficiente (MultiPaxos só tolera falha de parada, não Byzantine), então
    nenhuma mensagem adicional precisa ser trocada -- diferente do ISS clássico, que também não
    troca líderes nem redistribui buckets num checkpoint (grupos de dados são estáticos).
    """
    req = st.current_request
    gid = req.group_id
    st.group_last_checkpoint_sn[gid] = req.sn
    st.checkpoints_done += 1
    group_count = st.group_commit_count.get(gid, 0)
    num_groups = max(st.epoch_mgr.sn_stride, 1)
    group_interval = max(st.checkpoint_interval // num_groups, 1)

    st.phase = Phase.CHECKPOINT
    st.log_event(Phase.CHECKPOINT, "CHECKPOINT",
                 f"G{gid} SN={req.sn} | Intervalo do grupo: {group_interval} commits\n"
                 f"Sem mensagem nova: o proprio COMMIT (maioria de ACCEPTED)\n"
                 f"ja prova durabilidade -- log do grupo pode ser truncado",
                 "purple")

    st.info_text = (
        f"CHECKPOINT (por grupo) — G{gid} salvando progresso\n\n"
        f"Só os membros do G{gid} confirmam entre si (implicitamente,\n"
        f"pelo próprio commit) que estão sincronizados até a\n"
        f"decisão nº {req.sn} DESTE grupo.\n\n"
        f"Nenhuma mensagem nova é trocada: o COMMIT que já\n"
        f"aconteceu (maioria de ACCEPTED) é a mesma prova que um\n"
        f"checkpoint buscaria confirmar.\n\n"
        f"Diferente do checkpoint global do ISS clássico: aqui cada\n"
        f"grupo tem seu próprio progresso, porque nenhum nó vê os\n"
        f"commits de grupos dos quais não é membro.\n\n"
        f"─── Detalhes ───\n"
        f"Checkpoint nº {st.checkpoints_done} (total, todos os grupos) | "
        f"G{gid}: {group_count} commits locais, intervalo a cada {group_interval}"
    )

    # Sem mensagens novas na rede: o checkpoint é inferido do COMMIT que já aconteceu.
    st.messages = []


def phase_retransmit(st: SimState):
    """Retransmissão — líder não recebeu quorum, reenvia ACCEPT."""
    req = st.current_request
    group = st.groups[req.group_id] if req.group_id < len(st.groups) else st.groups[0]

    st.phase = Phase.RETRANSMIT
    st.log_event(Phase.RETRANSMIT, "TIMEOUT -> Retransmissao",
                 f"Lider Node {req.leader} nao recebeu quorum de ACCEPTED\n"
                 f"Reenviando ACCEPT para G{req.group_id}",
                 "red")

    st.info_text = (
        f"TIMEOUT! Retransmitindo...\n\n"
        f"O líder (Node {req.leader}) esperou uma resposta\n"
        f"mas nem todos responderam a tempo.\n\n"
        f"Isso pode acontecer por:\n"
        f"• Rede lenta entre os nós\n"
        f"• Um nó sobrecarregado\n"
        f"• Mensagem perdida no caminho\n\n"
        f"Solução: o líder REENVIA a proposta.\n"
        f"O protocolo é seguro: reenviar não causa\n"
        f"problemas (mensagens duplicadas são ignoradas).\n\n"
        f"─── Detalhes (mpxInstance.tick) ───\n"
        f"acceptRtxEvery expirou → re-ACCEPT\n"
        f"SN={req.sn} | Ballot={req.ballot}"
    )

    st.messages = [Message(
        MsgType.ACCEPT, req.leader, nid,
        label=f"RE-ACCEPT sn={req.sn}",
        detail=f"retransmit ballot={req.ballot}",
        sn=req.sn,
        ballot=req.ballot,
        batch_digest=req.batch_digest,
    ) for nid in group.members]


def phase_done(st: SimState):
    """Instância completa (o próximo SN do grupo nasce em seguida)."""
    req = st.current_request
    st.phase = Phase.DONE
    st.log_event(Phase.DONE, "Instância completa",
                 f"G{req.group_id} SN={req.sn} | {req.batch_requests} pedido(s) | Committed: {st.committed}",
                 "green")
    st.info_text = (
        f"Instância G{req.group_id} SN={req.sn} concluída\n\n"
        f"O grupo abre a próxima posição do log (SN "
        f"{st.epoch_mgr.next_sn_for(req.group_id)}) e refaz\n"
        f"PREPARE → PROMISE antes de cortar o próximo batch.\n\n"
        f"Total de decisões: {st.committed}"
    )


