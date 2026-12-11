"""Separate unfinished production from an earlier completed round without credits."""
import hashlib,json,uuid
from django.core.exceptions import ValidationError
from .models import RoastGroup,IncomingOrderLine,RoastedStockAllocation,PlanEvent

def continue_remaining(plan,group,actor):
    # Caller holds the active plan lock; this changes planning associations only.
    from .completed_orders import completed_line_ids
    if not actor.is_active or not actor.is_staff:raise ValidationError('Staff access is required.')
    if group.plan_id!=plan.pk or plan.closed_at or plan.removed_at or plan.historical:raise ValidationError('Use an active profile on this plan.')
    if group.legacy_order_id:raise ValidationError('Review the original custom order before separating its production.')
    done=completed_line_ids(plan)
    lines=list(IncomingOrderLine.objects.select_for_update(of=('self',)).filter(group=group).select_related('group__coffee','group__label_variant','product_coffee','product_label').order_by('pk'))
    pending=[line for line in lines if line.pk not in done]
    if not pending or len(pending)==len(lines):raise ValidationError('Choose a profile containing both completed and unfinished orders.')
    if RoastedStockAllocation.objects.filter(line__in=pending,status='used').exists():raise ValidationError('A remaining item already has recorded stock usage. Review that physical work before separating it.')
    if plan.events.filter(action__in=['green_request','green_approve'],details__group=group.pk).exists():raise ValidationError('This profile has a green-origin review. Review its recipe scope before separating work.')
    key=hashlib.sha256(json.dumps(['remaining-round',group.pk,[line.pk for line in pending],str(uuid.uuid4())]).encode()).hexdigest()
    target=RoastGroup.objects.create(plan=plan,key=key,coffee=group.coffee,label_variant=group.label_variant,roast_level=group.roast_level,target_finish_temp_f=group.target_finish_temp_f,loss_override=group.loss_override,auto_batches=False)
    before=[]
    for line in pending:
        before.append({'id':line.pk,'group':line.group_id,'coffee':line.ordered_coffee.pk,'label':line.ordered_label.pk if line.ordered_label else None})
        coffee,label=line.ordered_coffee,line.ordered_label
        line.product_coffee=coffee;line.product_label=label;line.group=target
        line.save(update_fields=['product_coffee','product_label','group'])
    drafts=list(group.planned_batches.filter(batch__isnull=True).values_list('pk',flat=True))
    group.planned_batches.filter(pk__in=drafts).update(group=target)
    PlanEvent.objects.create(plan=plan,actor=actor,action='production_round',details={'old_group':group.pk,'new_group':target.pk,'lines':before,'drafts_moved':drafts,'meaning':'Remaining work starts a separate manually sized production round. Recorded roasts, completed demand, stock and packing progress stay unchanged; no output or inventory credit is created.'})
    return target
