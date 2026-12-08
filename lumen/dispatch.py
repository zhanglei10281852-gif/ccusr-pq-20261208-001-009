
import json

from .inventory import current_boot, device_for, load_for
from .model import CommandState, DomainError, PlanState, Span
from .planning import context_hash, plan_row, plan_view, planning_context
from .storage import audit, bounded_page, required
from .telemetry import usable_contact
from .timeline import current_supply


def command_view(row):
    return {
        'command': row['id'],
        'plan': row['plan'],
        'load': row['load'],
        'device': row['device'],
        'boot': row['generation'],
        'port': row['port'],
        'mount': row['mount'],
        'booking': row['booking'],
        'window': [row['start'], row['end']],
        'mw': row['mw'],
        'grade': row['grade'],
        'state': row['state'],
        'offered_at': row['offer_at'],
        'applied_event': row['applied_event'],
        'reason': row['final_reason'],
    }


def command_for(db, number):
    return required(db, 'SELECT c.*,l.port FROM commands c JOIN loads l ON l.name=c.load WHERE c.id=?',
                    (number,), '下发指令')


def command_page(db, plan, after, limit):
    bounded_page(limit)
    plan_row(db, plan)
    entries = db.execute(
        'SELECT c.*,l.port FROM commands c JOIN loads l ON l.name=c.load '
        'WHERE c.plan=? AND c.id>? ORDER BY c.id LIMIT ?', (plan, after, limit)
    )
    return [command_view(row) for row in entries]


def check_reserved_window(db, window, claims, now):
    overlapping = db.execute(
        "SELECT name FROM plans WHERE state IN ('released','closed') AND released_at IS NOT NULL "
        "AND start<? AND end>? AND (close_at IS NULL OR close_at>=start) LIMIT 1",
        (window.end, window.start),
    ).fetchone()
    if overlapping:
        raise DomainError('plan-overlap', f'展台母线已经留给 {overlapping["name"]}')
    for load in {claim['load'] for claim in claims}:
        config = load_for(db, load)
        if not config.rest_ticks:
            continue
        first = min(item['window']['start'] for item in claims if item['load'] == load)
        last = max(item['window']['end'] for item in claims if item['load'] == load)
        clash = db.execute(
            "SELECT id FROM commands WHERE load=? AND start<? AND end>? "
            "AND (state!='canceled' OR offer_at IS NOT NULL) LIMIT 1",
            (load, last+config.rest_ticks, first-config.rest_ticks),
        ).fetchone()
        if clash:
            raise DomainError('reserved-rest', f'{load} 与已保留的通道恢复间隔冲突')


def release(db, name, now):
    row = plan_row(db, name)
    if row['state'] == PlanState.RELEASED:
        return plan_view(row)
    if row['state'] != PlanState.DRAFT:
        raise DomainError('plan-closed', '封存的方案不能再下发')
    if now < row['built_at'] or now >= row['start']:
        raise DomainError('release-time', '确认时刻须在拟定后且演示窗口之前')
    body = json.loads(row['body'])
    if not body['feasible']:
        raise DomainError('plan-infeasible', '该方案含未兑现的最低承诺')
    window = Span(row['start'], row['end'])
    if context_hash(planning_context(db, window)) != row['snapshot']:
        raise DomainError('plan-stale', '现场启动、预约或预报已变化，需重新拟定')
    check_reserved_window(db, window, body['claims'], now)
    for claim in body['claims']:
        endpoint = body['endpoints'][claim['load']]
        interval = claim['window']
        cursor = db.execute(
            'INSERT INTO commands(plan,load,device,generation,mount,booking,start,end,mw,grade,state) '
            'VALUES(?,?,?,?,?,?,?,?,?,?,?)',
            (name, claim['load'], endpoint['device'], endpoint['boot'], endpoint['mount'], claim['booking'],
             interval['start'], interval['end'], claim['power_mw'], claim['grade'], CommandState.QUEUED),
        )
        if cursor.lastrowid >= 2**32:
            raise DomainError('command-space-exhausted', '报文可表达的指令编号已用完')
    db.execute('UPDATE plans SET state=?,released_at=? WHERE name=?', (PlanState.RELEASED, now, name))
    audit(db, 'plan.release', name, now, {'commands': len(body['claims']), 'snapshot': row['snapshot']})
    return plan_view(plan_row(db, name))


def end_command(db, row, state, reason, now):
    db.execute('UPDATE commands SET state=?,final_reason=? WHERE id=?', (state, reason, row['id']))
    audit(db, 'command.' + state.value, str(row['id']), now, {'reason': reason, 'plan': row['plan']})


def retire_commands(db, now, device=None):
    sql = "SELECT c.* FROM commands c WHERE state IN ('queued','offered') AND "
    sql += '(end<=? OR NOT EXISTS (SELECT 1 FROM boots b WHERE b.device=c.device '
    sql += 'AND b.generation=c.generation AND b.close_tick IS NULL))'
    args = [now]
    if device is not None:
        sql += ' AND device=?'
        args.append(device)
    for row in db.execute(sql, args).fetchall():
        reason = 'window-ended' if row['end'] <= now else 'boot-changed'
        end_command(db, row, CommandState.EXPIRED, reason, now)


def close(db, name, now):
    row = plan_row(db, name)
    if row['state'] == PlanState.CLOSED:
        return plan_view(row)
    if now < (row['released_at'] if row['released_at'] is not None else row['built_at']):
        raise DomainError('close-time', '封存时刻早于已有决定')
    retire_commands(db, now)
    for item in db.execute(
        "SELECT * FROM commands WHERE plan=? AND state IN ('queued','offered')", (name,)
    ).fetchall():
        end_command(db, item, CommandState.CANCELED, 'plan-closed', now)
    db.execute('UPDATE plans SET state=?,close_at=? WHERE name=?', (PlanState.CLOSED, now, name))
    audit(db, 'plan.close', name, now, {'released_at': row['released_at']})
    return plan_view(plan_row(db, name))


def active_commitments(db, tick):
    sql = ("SELECT COALESCE(SUM(mw),0) FROM commands WHERE start<=? AND end>? "
           "AND offer_at IS NOT NULL AND offer_at<=?")
    return db.execute(sql, (tick, tick, tick)).fetchone()[0]


def previous_proven(db, row):
    earlier = db.execute(
        'SELECT * FROM commands WHERE load=? AND end=? ORDER BY id DESC LIMIT 1',
        (row['load'], row['start']),
    ).fetchone()
    spec = load_for(db, row['load'])
    if earlier is not None and earlier['state'] == CommandState.APPLIED:
        return abs(earlier['mw'] - row['mw']) <= spec.ramp_mw
    return row['mw'] <= spec.ramp_mw


def poll(db, device, generation, now):
    spec = device_for(db, device)
    boot = current_boot(db, device)
    if spec.role != 'controller':
        raise DomainError('poll-role', '仅展台控制板可以领取指令', status=422)
    if boot is None or boot['generation'] != generation or boot['open_tick'] > now:
        raise DomainError('poll-boot', '领取请求来自未知或已结束的启动代')
    retire_commands(db, now, device)
    supply = current_supply(db, now, now)
    rows = db.execute(
        'SELECT c.*,l.port FROM commands c JOIN loads l ON l.name=c.load '
        'JOIN plans p ON p.name=c.plan JOIN bookings b ON b.name=c.booking '
        "WHERE c.device=? AND c.generation=? AND c.state IN ('queued','offered') "
        "AND c.start<=? AND c.end>? AND p.state='released' "
        'ORDER BY b.priority DESC,c.start,c.id', (device, generation, now, now),
    ).fetchall()
    committed = active_commitments(db, now)
    offers, withheld = [], []
    for row in rows:
        contact = usable_contact(db, spec, row['port'], now)
        offered = row['state'] == CommandState.OFFERED
        provisional = committed if offered else committed + row['mw']
        reason = gate_reason(supply['range_mw'], contact, provisional, db, row)
        if reason:
            withheld.append({'command': row['id'], 'reason': reason})
            continue
        if not offered:
            db.execute('UPDATE commands SET state=?,offer_at=? WHERE id=?',
                       (CommandState.OFFERED, now, row['id']))
            audit(db, 'command.offer', str(row['id']), now,
                  {'contact': contact.event_id, 'supply': supply['events'], 'total_mw': provisional})
            committed = provisional
        offers.append(command_view(command_for(db, row['id'])))
    return {'device': device, 'boot': generation, 'at': now, 'supply': supply,
            'offers': offers, 'withheld': withheld, 'offered_mw': committed}


def gate_reason(power, contact, total, db, row):
    if not contact:
        return 'no-confirmed-contact'
    if power is None:
        return 'no-current-supply'
    if total > power[0]:
        return 'live-power-shortfall'
    if not previous_proven(db, row):
        return 'unproven-previous-level'
    return None


def validate_apply(db, event, row, payload):
    if row is None:
        return 'apply-unknown-command'
    if (event['device'], event['generation'], payload['mount'], payload['port'], payload['mw']) != (
        row['device'], row['generation'], row['mount'], row['port'], row['mw'],
    ):
        return 'apply-identity-mismatch'
    if row['state'] == CommandState.APPLIED:
        return 'apply-already-proven'
    if event['outcome'] != 'current':
        return 'apply-historical-boot'
    if row['state'] != CommandState.OFFERED or row['offer_at'] is None:
        return 'apply-without-offer'
    if plan_row(db, row['plan'])['state'] != PlanState.RELEASED:
        return 'apply-plan-closed'
    if not (max(row['start'], row['offer_at']) <= event['time_lo']
            <= event['time_hi'] <= event['received'] < row['end']):
        return 'apply-outside-lease'
    return None


def receive_apply(db, event):
    payload = json.loads(event['payload'])
    row = db.execute(
        'SELECT c.*,l.port FROM commands c JOIN loads l ON l.name=c.load WHERE c.id=?',
        (payload['command'],),
    ).fetchone()
    rejection = validate_apply(db, event, row, payload)
    if rejection:
        return rejection
    db.execute('UPDATE commands SET state=?,applied_event=? WHERE id=?',
               (CommandState.APPLIED, event['id'], row['id']))
    audit(db, 'command.apply', str(row['id']), event['received'],
          {'event': event['id'], 'common_time': [event['time_lo'], event['time_hi']]})
    return 'apply-confirmed'
