"""Wholesale completion clears selected finished items without losing shared production."""
import uuid,io,hashlib
from PIL import Image
from django.db import transaction
from django.utils import timezone
from django.test import Client
from django.contrib.auth import get_user_model
from portal.models import Coffee,RoastPlan,WholesaleOrder,IncomingOrderLine,Batch,PlannedBatch,Roaster,PackingProgress,PlanEvent,LabelArtwork
from portal.planning import group_for,summary
from portal.completed_orders import completed_line_ids,wholesale_review_token
from portal.finished_coverage import plan_coverage
from portal.packing import packing_context

def run_wholesale_completion_checks(client,user):
    with transaction.atomic():
        base=Coffee.objects.create(name='Fictional wholesale base',kind='blend',standard_roast='Medium',flavor_base_allowed=True)
        flavor=Coffee.objects.create(name='Fictional wholesale flavor',kind='flavored',standard_roast='Medium',roast_base=base)
        plan=RoastPlan.objects.create(created_by=user,accepted_by=user,accepted_at=timezone.now())
        group=group_for(plan,{'coffee':base,'roast_level':'Medium'})
        order=WholesaleOrder.objects.create(plan=plan,customer='Fictional Cafe',request_key=uuid.uuid4(),request_hash='fixture',created_by=user)
        def item(coffee):return IncomingOrderLine.objects.create(group=group,wholesale_order=order,product_coffee=coffee,reference='Fictional wholesale',source='manual',finished_oz=12,grind='whole',packaging=[{'size_oz':12,'bags':1,'per_sheet':4}])
        done=item(base);pending=item(flavor)
        raw=io.BytesIO();Image.new('RGB',(30,40),'green').save(raw,format='PNG');raw=raw.getvalue()
        for coffee in (base,flavor):LabelArtwork.objects.create(coffee=coffee,size_oz=12,roast_level='Medium',per_sheet=4,image_data=raw,image_format='PNG',source_name='fictional-wholesale.png',active=True,width=30,height=40,sha256=hashlib.sha256(raw).hexdigest(),uploaded_by=user)
        assert f'{done.pk}-0' in client.get(f'/labels/?plan={plan.pk}').context['form']['selected'].value()
        batch=Batch.objects.create(date=plan.date,operator=user,roaster=Roaster.objects.order_by('max_green_oz').first(),coffee=base,green_oz=16,roasted_oz=13,roast_level='Medium',planned_group=group,measured_at=timezone.now(),roasted_at=timezone.now(),cooled_at=timezone.now())
        PlannedBatch.objects.create(group=group,roaster=batch.roaster,green_oz=16,batch=batch)
        physical=list(Batch.objects.filter(pk=batch.pk).values());lines=list(IncomingOrderLine.objects.filter(group=group).order_by('pk').values());coverage=plan_coverage(plan)['rows'];target=summary(group,plan.estimated_loss_pct)['target']
        response=client.post('/planning/',{'plan':plan.pk,'version':plan.version,'action':'remove_order','line':done.pk})
        assert response.status_code==302 and response.url==f'/plans/{plan.pk}/complete-wholesale/'
        plan.refresh_from_db();url=response.url
        page=client.get(url);assert page.status_code==200 and b'Select unflavored items' in page.content
        token=page.context['review_token'];data={'review_token':token,'confirmed':'on','lines':[done.pk]}
        assert client.post(url,{'review_token':token,'lines':[done.pk]}).status_code==409
        assert client.post(url,{**data,'review_token':'forged'}).status_code==409
        csrf=Client(enforce_csrf_checks=True,HTTP_HOST='localhost');csrf.force_login(user);assert csrf.post(url,data).status_code==403
        outsider=get_user_model().objects.create_user('fixture-no-wholesale-complete',password='fictional-password-only')
        limited=Client(HTTP_HOST='localhost');limited.force_login(outsider);assert limited.post(url,data).status_code==302
        done.grind='regular';done.save();assert client.post(url,data).status_code==409
        done.grind='whole';done.save();data['review_token']=wholesale_review_token(plan,user)
        assert client.post(url,data).status_code==302 and completed_line_ids(plan)=={done.pk}
        count=PlanEvent.objects.filter(plan=plan,action='wholesale_completed').count()
        assert client.post(url,data).status_code==302 and PlanEvent.objects.filter(plan=plan,action='wholesale_completed').count()==count
        assert [row['line'].pk for row in packing_context(plan)['rows']]==[pending.pk]
        assert len(packing_context(plan,include_completed=True)['rows'])==2
        page=client.get(f'/planning/?plan={plan.pk}');assert [line.pk for line in page.context['orders']]==[pending.pk]
        assert page.context['completed_wholesale_count']==1
        selected=client.get(f'/labels/?plan={plan.pk}').context['form']['selected'].value()
        assert f'{done.pk}-0' not in selected and f'{pending.pk}-0' in selected
        assert len(client.get(f'/planning/?plan={plan.pk}&show_completed=1').context['orders'])==2
        assert list(IncomingOrderLine.objects.filter(group=group).order_by('pk').values())==lines
        assert list(Batch.objects.filter(pk=batch.pk).values())==physical and not PackingProgress.objects.filter(line=done).exists()
        assert plan_coverage(plan)['rows']==coverage and summary(group,plan.estimated_loss_pct)['target']==target
        # A later correction invalidates the decision instead of hiding changed work.
        done.grind='regular';done.save();assert not completed_line_ids(plan)
        done.grind='whole';done.save();assert completed_line_ids(plan)=={done.pk}
        # Completed coffee keeps its consumption: partial completion cannot make
        # the remaining flavor look covered by the same finished production.
        plan.accepted_at=None;plan.accepted_by=None;plan.save(update_fields=['accepted_at','accepted_by'])
        assert client.post(f'/plans/{plan.pk}/accept/',{'version':plan.version}).status_code==302
        plan.refresh_from_db();assert plan.accepted_at is None
        from portal.completed_orders import archive_wholesale_lines
        archive_wholesale_lines(plan,[pending.pk],user,'All physical work completed; recorded weight gap retained')
        assert client.post(f'/plans/{plan.pk}/accept/',{'version':plan.version}).status_code==302
        plan.refresh_from_db();assert plan.accepted_at
        active_page=client.get(f'/planning/?plan={plan.pk}')
        assert active_page.context['groups']==[] and active_page.context['total_green']==0
        history=client.get(f'/planning/?plan={plan.pk}&show_completed=1')
        assert history.context['groups'][0]['all_orders_completed'] and b'historical discrepancy' in history.content
        assert plan_coverage(plan)['rows']==coverage and list(Batch.objects.filter(pk=batch.pk).values())==physical
        transaction.set_rollback(True)
    print('PASS: selected wholesale completion after production starts, untouched flavor demand/physical records/coverage, visible history, stale/source/role/CSRF/replay guards.')
