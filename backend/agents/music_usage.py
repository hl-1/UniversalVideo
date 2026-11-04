"""Reconcile music's compatibility ledger atomically with the public model ledger."""
from datetime import timezone
import time

from fastapi import HTTPException


def reconcile_business(cursor, task, call, actual, details):
    from backend.modules.music.agent import diagnostics, store
    from backend.modules.music.discovery import profile_store
    profile = task['kind'] == 'music_profile'
    marker = store.execution_lease.set(None)
    try:
        row = (profile_store.get_run(cursor, task['user_id'], task['business_ref'], True) if profile else
               store.get(cursor, task['business_ref'], task['user_id'], lock=True, include_deleted=True))
        context = dict(row['context'])
        requests = [dict(r) for r in context.get('model_requests', [])]
        linked = call.get('usage', {}).get('business_request_id')
        matches = [r for r in requests if r['id'] == linked] if linked else []
        if not linked:
            # Old serial calls had no explicit link. Accept only one matching pending reservation.
            stamp = call['created_at'].replace(tzinfo=timezone.utc).timestamp()
            matches = [r for r in requests if r['state'] == 'unconfirmed'
                and (profile or r.get('phase') == call['phase']) and abs(r.get('started_at', 0)-stamp) <= 5]
        if len(matches) != 1:
            raise HTTPException(409, '无法唯一关联音乐用量记录，未修改任何账本')
        request = matches[0]
        if request['state'] == 'settled' and request.get('actual') != actual:
            raise HTTPException(409, '音乐用量已结算且数值不一致，未修改任何账本')
        request.update(state='settled', actual=actual, usage=details, error=None,
            dispatched=bool(call['dispatched']), gateway_call_id=call['id'], settled_at=time.time(),
            reservation_delta=actual-request['reserved'])
        context['model_requests'] = requests
        confirmed = sum(r.get('actual') or 0 for r in requests if r['state'] == 'settled')
        context['actual_tokens'] = confirmed
        context['budget'] = context.get('budget', {}) | {'tokens':confirmed}
        pending = any(r['state'] in {'unconfirmed','in_flight'} for r in requests)
        changes = {}
        if not pending:
            context.pop('usage_pending', None)
            if row['status'] == 'usage_pending' or context.get('model_stop') in {'公共网关停止调用', '模型用量未确认，已停止后续调用',
                    '画像用量待确认，暂停新增付费调用'}:
                context.pop('model_stop', None)
            if isinstance(context.get('error'), dict) and context['error'].get('code') == 'MODEL_USAGE_PENDING':
                context['error'] = None
            context['message'] = '模型用量已核对，可继续任务或新建任务'
            if row['status'] == 'usage_pending':
                changes.update(status='interrupted', worker_id=None, lease_until=None)
        context = diagnostics.append(context, diagnostics.build('budget', 'succeeded',
            run_id=row['run_id'], actual=confirmed, request_id=call['id'], message='模型用量已核对，两套记录已同步'))
        changes['context'] = context
        if profile:
            profile_store.update_run(cursor, row, **changes)
        else:
            if row.get('result'):
                changes['result'] = row['result'] | {'budget':context['budget']}
            store.update(cursor, row, **changes)
    finally:
        store.execution_lease.reset(marker)
