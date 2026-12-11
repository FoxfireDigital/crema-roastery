"""Completed work leaves active lists while its demand and production stay recorded."""
import hashlib,json
from django.core.exceptions import ValidationError
from django.db import transaction
from .models import ImportOrder,IncomingOrderLine,OrderReviewEvent,PlanEvent,RoastPlan

def completion_fingerprint(order):
    # Shipping/label purchases do not undo a production completion decision.
    lines=[{k:v for k,v in line.items() if k not in ('fulfilled','api_line_id')} for line in order.lines]
    values=[order.pk,order.external_id,order.imported_plan_id,str(order.imported_at),
            order.source_signature,lines,order.instructions]
    return hashlib.sha256(json.dumps(values,sort_keys=True,default=str).encode()).hexdigest()

def allocation_snapshot(order,plan):
    return json.loads(json.dumps(list(IncomingOrderLine.objects.filter(import_order=order,group__plan=plan).order_by('pk').values()),default=str))

def completed_order_ids(plan):
    if not plan:return set()
    result=set();seen=set()
    events=OrderReviewEvent.objects.filter(order__imported_plan=plan,after__has_key='production_completion').select_related('order').order_by('-pk')
    for event in events:
        if event.order_id in seen:continue
        seen.add(event.order_id);order=event.order;decision=event.after['production_completion']
        if (decision.get('state')=='completed' and decision.get('plan')==plan.pk
            and decision.get('fingerprint')==completion_fingerprint(order)
            and decision.get('allocations')==allocation_snapshot(order,plan)
            and order.imported_at and not order.source_changed and not order.cancelled and not order.source_flags):
            result.add(order.pk)
    return result

@transaction.atomic
def archive_completed_orders(plan,order_ids,actor,reason):
    if not actor.is_active or not actor.is_staff:raise ValidationError('Staff access is required.')
    if not str(reason).strip() or len(reason)>500:raise ValidationError('Record a completion reason, up to 500 characters.')
    plan=RoastPlan.all_objects.select_for_update().get(pk=plan.pk)
    if plan.closed_at or plan.removed_at or plan.historical:raise ValidationError('Use an active plan.')
    ids=set(order_ids);orders=list(ImportOrder.objects.select_for_update().filter(pk__in=ids,imported_plan=plan,imported_at__isnull=False))
    if {o.pk for o in orders}!=ids:raise ValidationError('An order moved or is no longer assigned to this plan.')
    done=completed_order_ids(plan);changed=[]
    for order in orders:
        if order.pk in done:continue
        if order.source_changed or order.cancelled or order.source_flags:raise ValidationError('Review changed source items before recording completion.')
        lines=allocation_snapshot(order,plan)
        if not lines:raise ValidationError('This order has no current allocations on this plan.')
        OrderReviewEvent.objects.create(order=order,actor=actor,before={},after={'production_completion':{
            'state':'completed','plan':plan.pk,'fingerprint':completion_fingerprint(order),
            'reason':reason,'allocations':lines,
            'meaning':'Owner-confirmed completed work; hide from active lists. Keep recorded demand, source links, results and stock unchanged.'}})
        changed.append(order.pk)
    if changed:PlanEvent.objects.create(plan=plan,actor=actor,action='orders_completed',details={'orders':changed,'reason':reason,'demand_and_results_retained':True})
    return changed


COMPLETION_SALT='crema-order-completion-v1'

def review_token(order,user):
    from django.core import signing
    from .production_orders import source_fingerprint
    return signing.dumps({'order':order.pk,'actor':user.pk,'plan_version':order.imported_plan.version,
        'source':source_fingerprint(order),'allocations':hashlib.sha256(json.dumps(allocation_snapshot(order,order.imported_plan),sort_keys=True).encode()).hexdigest()},salt=COMPLETION_SALT)

from django.contrib.admin.views.decorators import staff_member_required
from django.views.decorators.http import require_http_methods

@staff_member_required
@require_http_methods(['GET','POST'])
def complete_order(request,pk):
    from django.core import signing
    from django.contrib import messages
    from django.shortcuts import get_object_or_404,redirect,render
    from .production_orders import source_hold_reason
    from .packing import applicable_steps
    from .models import PackingProgress
    order=get_object_or_404(ImportOrder.objects.select_related('imported_plan'),pk=pk)
    if not order.imported_plan_id:return redirect('order_import')
    error='';status=200
    if request.method=='POST':
        try:
            with transaction.atomic():
                plan=RoastPlan.all_objects.select_for_update().get(pk=order.imported_plan_id)
                order=ImportOrder.objects.select_for_update(of=('self',)).select_related('imported_plan').get(pk=pk)
                if order.imported_plan_id!=plan.pk:raise ValidationError('This order moved. Reload before completing it.')
                token=signing.loads(request.POST.get('review_token',''),salt=COMPLETION_SALT,max_age=1800)
                expected=signing.loads(review_token(order,request.user),salt=COMPLETION_SALT)
                if token!=expected:raise ValidationError('The order, packing details or plan changed. Reload before completing it.')
                if request.POST.get('confirmed')!='on':raise ValidationError('Confirm that all production and packing for this order are complete.')
                if order.dismissed_at or source_hold_reason(order):raise ValidationError(source_hold_reason(order) or 'Review the dismissed order before completing it.')
                archive_completed_orders(plan,[order.pk],request.user,request.POST.get('reason','').strip() or 'Operator confirmed all production and packing complete in Crema.')
            messages.success(request,'Order completed and cleared from active work. Production history and recorded stock are retained.')
            return redirect('/planning/?plan='+str(plan.pk))
        except (ValidationError,signing.BadSignature) as exc:
            error='; '.join(exc.messages) if isinstance(exc,ValidationError) else 'The review expired. Reload before completing the order.';status=409
    lines=list(IncomingOrderLine.objects.filter(import_order=order,group__plan=order.imported_plan).select_related('group__coffee','product_coffee','product_label'))
    progress={p.line_id:p for p in PackingProgress.objects.filter(line__in=lines)}
    missing=any(not progress.get(line.pk) or any(not getattr(progress[line.pk],key) for key,_ in applicable_steps(line)) for line in lines)
    plan=order.imported_plan;completed=order.pk in completed_order_ids(plan)
    blocked='Use an active plan.' if plan.closed_at or plan.removed_at or plan.historical else source_hold_reason(order) or ('Review the dismissed order first.' if order.dismissed_at else '')
    return render(request,'portal/complete_order.html',{'order':order,'lines':lines,'completed':completed,'blocked':blocked,'missing_checks':missing,'error':error,'review_token':review_token(order,request.user)},status=status)


def line_snapshots(plan):
    return {row['id']:json.loads(json.dumps(row,default=str)) for row in IncomingOrderLine.objects.filter(group__plan=plan).order_by('pk').values()}

def completed_line_ids(plan):
    if not plan:return set()
    result=set(IncomingOrderLine.objects.filter(group__plan=plan,import_order_id__in=completed_order_ids(plan)).values_list('pk',flat=True))
    snapshots=line_snapshots(plan);seen=set()
    for event in plan.events.filter(details__has_key='production_line_completion').order_by('-pk'):
        for decision in event.details['production_line_completion']:
            pk=decision.get('line')
            if pk in seen:continue
            seen.add(pk)
            if decision.get('state')=='completed' and decision.get('snapshot')==snapshots.get(pk):result.add(pk)
    return result

@transaction.atomic
def archive_wholesale_lines(plan,line_ids,actor,reason):
    if not actor.is_active or not actor.is_staff:raise ValidationError('Staff access is required.')
    if not str(reason).strip() or len(reason)>500:raise ValidationError('Record a completion note, up to 500 characters.')
    plan=RoastPlan.all_objects.select_for_update().get(pk=plan.pk)
    if plan.closed_at or plan.removed_at or plan.historical:raise ValidationError('Use an active plan.')
    ids=set(line_ids)
    if not ids or len(ids)>500:raise ValidationError('Select between one and 500 wholesale items.')
    lines=list(IncomingOrderLine.objects.select_for_update().filter(pk__in=ids,group__plan=plan,source='manual',wholesale_order__isnull=False).order_by('pk'))
    if {line.pk for line in lines}!=ids:raise ValidationError('A selected item moved or is not an active wholesale item on this plan.')
    done=completed_line_ids(plan);snapshots=line_snapshots(plan)
    decisions=[{'line':line.pk,'state':'completed','snapshot':snapshots[line.pk]} for line in lines if line.pk not in done]
    if decisions:PlanEvent.objects.create(plan=plan,actor=actor,action='wholesale_completed',details={'production_line_completion':decisions,'reason':reason,'demand_and_results_retained':True})
    return [decision['line'] for decision in decisions]

WHOLESALE_COMPLETION_SALT='crema-wholesale-completion-v1'

def wholesale_review_token(plan,user):
    from django.core import signing
    rows=list(IncomingOrderLine.objects.filter(group__plan=plan,wholesale_order__isnull=False).order_by('pk').values())
    return signing.dumps({'plan':plan.pk,'version':plan.version,'actor':user.pk,'rows':hashlib.sha256(json.dumps(rows,default=str,sort_keys=True).encode()).hexdigest()},salt=WHOLESALE_COMPLETION_SALT)

@staff_member_required
@require_http_methods(['GET','POST'])
def complete_wholesale(request,pk):
    from django.core import signing
    from django.contrib import messages
    from django.shortcuts import get_object_or_404,redirect,render
    plan=get_object_or_404(RoastPlan,pk=pk)
    error='';status=200
    if request.method=='POST':
        try:
            with transaction.atomic():
                plan=RoastPlan.objects.select_for_update().get(pk=pk)
                token=signing.loads(request.POST.get('review_token',''),salt=WHOLESALE_COMPLETION_SALT,max_age=1800)
                if token!=signing.loads(wholesale_review_token(plan,request.user),salt=WHOLESALE_COMPLETION_SALT):raise ValidationError('This plan or its wholesale items changed. Reload before completing items.')
                if request.POST.get('confirmed')!='on':raise ValidationError('Confirm that the selected coffees and packing are complete.')
                selected=[int(value) for value in request.POST.getlist('lines')]
                changed=archive_wholesale_lines(plan,selected,request.user,request.POST.get('reason','').strip() or 'Operator confirmed selected wholesale coffees and packing complete.')
            messages.success(request,f'{len(changed)} wholesale items completed and cleared from active work. Recorded production and stock are retained.')
            return redirect('/planning/?plan='+str(plan.pk))
        except (ValidationError,signing.BadSignature,ValueError) as exc:
            error='; '.join(exc.messages) if isinstance(exc,ValidationError) else 'The selection or review expired. Reload before completing items.';status=409
    done=completed_line_ids(plan)
    lines=list(IncomingOrderLine.objects.filter(group__plan=plan,wholesale_order__isnull=False).select_related('group__coffee','product_coffee','product_label','wholesale_order').order_by('wholesale_order_id','pk'))
    for line in lines:line.production_completed=line.pk in done
    return render(request,'portal/complete_wholesale.html',{'plan':plan,'lines':lines,'error':error,'review_token':wholesale_review_token(plan,request.user)},status=status)
