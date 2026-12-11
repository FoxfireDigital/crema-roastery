"""Fresh rounds retain completed consumption instead of inventing supply."""
import uuid
from django.db import transaction
from django.utils import timezone
from portal.models import Coffee,RoastPlan,WholesaleOrder,IncomingOrderLine,Batch,PlannedBatch,Roaster,RoastedStockAllocation,LabelVariant
from portal.planning import group_for,summary,split_weights
from portal.completed_orders import archive_wholesale_lines,completed_line_ids
from portal.planning_rounds import continue_remaining
from portal.autobatches import sync_plan
from decimal import Decimal

def run_planning_rounds_checks(client,user):
 with transaction.atomic():
    base=Coffee.objects.create(name='Fictional round base',kind='blend',standard_roast='Medium',flavor_base_allowed=True)
    flavor=Coffee.objects.create(name='Fictional round flavor',kind='flavored',standard_roast='Medium',roast_base=base)
    plan=RoastPlan.objects.create(created_by=user);group=group_for(plan,{'coffee':base,'roast_level':'Medium'})
    order=WholesaleOrder.objects.create(plan=plan,customer='Fictional rounds',request_key=uuid.uuid4(),request_hash='fixture',created_by=user)
    def line(coffee,oz):return IncomingOrderLine.objects.create(group=group,wholesale_order=order,product_coffee=coffee,source='manual',finished_oz=oz,grind='whole',packaging=[{'size_oz':oz,'bags':1,'per_sheet':4}])
    done=line(base,24);pending=line(flavor,12)
    label=LabelVariant.objects.create(coffee=base,name='Fictional round label')
    group.label_variant=label;group.save(update_fields=['label_variant'])
    inherited=IncomingOrderLine.objects.create(group=group,wholesale_order=order,source='manual',finished_oz=12,grind='whole',packaging=[{'size_oz':12,'bags':1,'per_sheet':4}])
    machine=Roaster.objects.order_by('max_green_oz').first()
    actual=Batch.objects.create(date=plan.date,operator=user,roaster=machine,coffee=base,label_variant=label,green_oz=16,roasted_oz=13,roast_level='Medium',planned_group=group,measured_at=timezone.now(),roasted_at=timezone.now(),cooled_at=timezone.now())
    PlannedBatch.objects.create(group=group,roaster=machine,green_oz=16,batch=actual)
    draft=PlannedBatch.objects.create(group=group,roaster=machine,green_oz=32)
    physical=list(Batch.objects.filter(pk=actual.pk).values());completed_before=list(IncomingOrderLine.objects.filter(pk=done.pk).values());draft_before=PlannedBatch.objects.filter(pk=draft.pk).values().get()
    archive_wholesale_lines(plan,[done.pk],user,'Earlier physical work finished; records retained')
    target=continue_remaining(plan,group,user);assert not target.auto_batches
    done.refresh_from_db();pending.refresh_from_db();draft.refresh_from_db()
    assert done.group_id==group.pk and pending.group_id==target.pk and draft.group_id==target.pk
    inherited.refresh_from_db();assert inherited.product_coffee_id==base.pk and inherited.product_label_id==label.pk
    assert completed_line_ids(plan)=={done.pk}
    assert list(Batch.objects.filter(pk=actual.pk).values())==physical
    assert list(IncomingOrderLine.objects.filter(pk=done.pk).values())==completed_before
    after=PlannedBatch.objects.filter(pk=draft.pk).values().get();assert {k:v for k,v in after.items() if k!='group_id'}=={k:v for k,v in draft_before.items() if k!='group_id'}
    assert summary(group,plan.estimated_loss_pct)['target']==24 and summary(group,plan.estimated_loss_pct)['started']==13
    assert summary(target,plan.estimated_loss_pct)['target']==24 and summary(target,plan.estimated_loss_pct)['started']==0
    assert not sync_plan(plan,user),'A manual production round was merged or resized by ordinary synchronization'
    pending.refresh_from_db();assert pending.group_id==target.pk and draft.pk in target.planned_batches.values_list('pk',flat=True)
    assert client.post(f'/plans/{plan.pk}/accept/',{'version':plan.version}).status_code==302
    plan.refresh_from_db();assert plan.accepted_at
    assert list(Batch.objects.filter(pk=actual.pk).values())==physical and not RoastedStockAllocation.objects.filter(line=pending).exists()
    transaction.set_rollback(True)
 print('PASS: remaining rounds preserve completed demand/results, move only unfinished allocations and unstarted drafts, survive flavor routing/pooling, and accept without historical supply credit.')
