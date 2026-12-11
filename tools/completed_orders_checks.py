"""Completed orders leave active lists without duplicating stock or demand."""
import copy,hashlib,io
from PIL import Image
from django.db import transaction
from django.utils import timezone
from django.core.exceptions import ValidationError
from portal.models import Coffee,RoastPlan,ImportOrder,IncomingOrderLine,PackingProgress,OrderReviewEvent,LabelArtwork
from portal.planning import group_for,summary
from portal.packing import packing_context
from portal.completed_orders import archive_completed_orders,completed_order_ids
from portal.finished_coverage import plan_coverage
from portal.production_orders import source_hold_reason
from portal.order_import import readiness

def run_completed_orders_checks(client,user):
    with transaction.atomic():
        coffee=Coffee.objects.create(name='Fictional completed order',standard_roast='Medium')
        plan=RoastPlan.objects.create(created_by=user,accepted_by=user,accepted_at=timezone.now())
        group=group_for(plan,{'coffee':coffee,'roast_level':'Medium'})
        order=ImportOrder.objects.create(external_id='fixture-completed',reference='#FICTIONAL-COMPLETE',received_at=timezone.now(),financial_status='paid',fulfillment_status='unfulfilled',lines=[{'quantity':1,'fulfilled':False}],source_signature='fixture',imported_plan=plan,imported_at=timezone.now())
        done=IncomingOrderLine.objects.create(group=group,import_order=order,reference=order.reference,product_coffee=coffee,finished_oz=12,grind='whole',packaging=[{'size_oz':12,'bags':1,'per_sheet':4}])
        waiting=IncomingOrderLine.objects.create(group=group,reference='Fictional wholesale',product_coffee=coffee,finished_oz=12,grind='whole',packaging=done.packaging)
        raw=io.BytesIO();Image.new('RGB',(30,40),'green').save(raw,format='PNG');raw=raw.getvalue()
        LabelArtwork.objects.create(coffee=coffee,size_oz=12,roast_level='Medium',per_sheet=4,image_data=raw,image_format='PNG',source_name='fictional-complete.png',active=True,width=30,height=40,sha256=hashlib.sha256(raw).hexdigest(),uploaded_by=user)
        before=list(IncomingOrderLine.objects.filter(group=group).order_by('pk').values())
        target=summary(group,plan.estimated_loss_pct)['target'];coverage=copy.deepcopy(plan_coverage(plan)['rows'])
        assert archive_completed_orders(plan,[order.pk],user,'Owner confirms completed work')==[order.pk]
        assert archive_completed_orders(plan,[order.pk],user,'Repeat')==[]
        assert completed_order_ids(plan)=={order.pk}
        assert list(IncomingOrderLine.objects.filter(group=group).order_by('pk').values())==before
        assert not PackingProgress.objects.filter(line=done).exists()
        assert summary(group,plan.estimated_loss_pct)['target']==target and plan_coverage(plan)['rows']==coverage
        from portal.plan_completion import completion_snapshot
        snapshot=completion_snapshot(plan);assert snapshot['owner_confirmed_completed_orders']==[order.pk]
        assert not any(snapshot['orders'][0]['packing'].values())
        order.refresh_from_db();assert order.imported_plan_id==plan.pk and not readiness(order)[0]
        assert [r['line'].pk for r in packing_context(plan)['rows']]==[waiting.pk]
        assert len(packing_context(plan,include_completed=True)['rows'])==2
        page=client.get(f'/planning/?plan={plan.pk}');assert page.status_code==200
        assert [x.pk for x in page.context['orders']]==[waiting.pk]
        assert len(client.get(f'/planning/?plan={plan.pk}&show_completed=1').context['orders'])==2
        labelpage=client.get(f'/labels/?plan={plan.pk}');assert labelpage.status_code==200
        form=labelpage.context['form'];assert form['selected'].value()==[f'{waiting.pk}-0']
        data={n:form[n].value() for n in ('revision','queue_token','layout','start_slot','left','top','width','height','gap_x','gap_y','offset_x','offset_y')}
        data.update(plan=plan.pk,selected=[f'{done.pk}-0'],checked='on',action='preview',fill_subscriptions='',fill_bestsellers='')
        response=client.post(f'/labels/?plan={plan.pk}',data);assert response.status_code==200 and response['Content-Type']=='application/pdf'
        order.fulfillment_status='fulfilled';order.api_source_signature='new-api-baseline';order.lines[0].update(fulfilled=True,api_line_id='fixture-api-id');order.save()
        assert completed_order_ids(plan)=={order.pk} and not source_hold_reason(order)
        from portal.order_import import import_rows
        assert not next(row for row in import_rows() if row['order'].pk==order.pk)['production_review_url']
        review_path=f'/imports/{order.pk}/production/'.encode()
        for url in ('/imports/',f'/planning/?plan={plan.pk}'):
            response=client.get(url);assert response.status_code==200 and review_path not in response.content
        order.source_changed=True;order.save()
        assert next(row for row in import_rows() if row['order'].pk==order.pk)['production_review_url']
        order.source_changed=False;order.save()
        order.source_changed=True;order.save();assert not completed_order_ids(plan)
        order.source_changed=False;order.save();done.finished_oz=13;done.save();assert not completed_order_ids(plan)
        done.finished_oz=12;done.save();assert completed_order_ids(plan)=={order.pk}
        other=RoastPlan.objects.create(created_by=user)
        try:archive_completed_orders(other,[order.pk],user,'Wrong plan')
        except ValidationError:pass
        else:raise AssertionError('Moved order accepted')
        assert OrderReviewEvent.objects.filter(order=order,after__has_key='production_completion').count()==1
        transaction.set_rollback(True)
    print('PASS: completed orders hide from active lists and default labels; history, demand, source assignment and manual reprints remain; source/allocation changes invalidate completion.')
