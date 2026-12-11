"""An operator can finish an order before or after buying its shipping label."""
from django.db import transaction
from django.test import Client
from django.contrib.auth import get_user_model
from django.utils import timezone
from portal.models import RoastPlan,ImportOrder,IncomingOrderLine,Coffee,PackingProgress,OrderReviewEvent,Batch,RoastedStockAllocation
from portal.planning import group_for
from portal.completed_orders import completed_order_ids,review_token
from portal.order_import import import_rows

def run_order_completion_checks(client,user):
    with transaction.atomic():
        coffee=Coffee.objects.create(name='Fictional self-service completion',standard_roast='Medium')
        plan=RoastPlan.objects.create(created_by=user,accepted_by=user,accepted_at=timezone.now())
        group=group_for(plan,{'coffee':coffee,'roast_level':'Medium'})
        order=ImportOrder.objects.create(external_id='fixture-self-complete',reference='#FICTIONAL-SELF-COMPLETE',received_at=timezone.now(),financial_status='paid',fulfillment_status='fulfilled',imported_plan=plan,imported_at=timezone.now())
        line=IncomingOrderLine.objects.create(group=group,import_order=order,product_coffee=coffee,reference=order.reference,finished_oz=16,grind='whole',packaging=[{'size_oz':16,'bags':1,'per_sheet':4}])
        url=f'/imports/{order.pk}/complete/'
        page=client.get(url);assert page.status_code==200 and page.context['missing_checks']
        assert not page.context['blocked'] and b'Complete order &amp; clear active work' in page.content
        assert next(row for row in import_rows() if row['order'].pk==order.pk)['production_complete_url']==url
        token=page.context['review_token'];data={'review_token':token,'confirmed':'on'}
        before=list(IncomingOrderLine.objects.filter(pk=line.pk).values())
        assert client.post(url,{'review_token':token}).status_code==409
        assert client.post(url,{**data,'review_token':'forged'}).status_code==409
        csrf=Client(enforce_csrf_checks=True,HTTP_HOST='localhost');csrf.force_login(user)
        assert csrf.post(url,data).status_code==403
        outsider=get_user_model().objects.create_user('fixture-no-completion',password='fictional-password-only')
        limited=Client(HTTP_HOST='localhost');limited.force_login(outsider)
        assert limited.get(url).status_code==302 and limited.post(url,data).status_code==302
        line.grind='regular';line.save()
        assert client.post(url,data).status_code==409,'Stale allocation review accepted'
        line.grind='whole';line.save()
        order.source_changed=True;order.save()
        assert client.post(url,{'review_token':review_token(order,user),'confirmed':'on'}).status_code==409
        order.source_changed=False;order.save();data['review_token']=review_token(order,user)
        assert client.post(url,data).status_code==302
        assert completed_order_ids(plan)=={order.pk}
        assert client.post(url,data).status_code==302,'Retry should not create another completion'
        assert OrderReviewEvent.objects.filter(order=order,after__has_key='production_completion').count()==1
        from portal.order_import import remove_import
        from django.core.exceptions import ValidationError
        try:remove_import(order.pk,user)
        except ValidationError:pass
        else:raise AssertionError('Completed work returned to the queue')
        assert list(IncomingOrderLine.objects.filter(pk=line.pk).values())==before
        assert not PackingProgress.objects.filter(line=line).exists()
        order.refresh_from_db();plan.refresh_from_db()
        assert order.fulfillment_status=='fulfilled' and order.imported_plan_id==plan.pk and plan.accepted_at
        page=client.get(url);assert page.context['completed'] and b'name="confirmed"' not in page.content
        row=next(row for row in import_rows() if row['order'].pk==order.pk)
        assert not row['production_complete_url'] and not row['production_review_url'] and row['production_completed']
        assert b'Complete order' not in client.get(f'/planning/?plan={plan.pk}').content
        # The same operator action also works before the shipping label is bought.
        unshipped=ImportOrder.objects.create(external_id='fixture-unshipped-complete',reference='#FICTIONAL-UNSHIPPED',received_at=timezone.now(),financial_status='paid',fulfillment_status='unfulfilled',imported_plan=plan,imported_at=timezone.now())
        IncomingOrderLine.objects.create(group=group,import_order=unshipped,product_coffee=coffee,reference=unshipped.reference,finished_oz=16,grind='whole',packaging=line.packaging)
        assert client.post(f'/imports/{unshipped.pk}/complete/',{'review_token':review_token(unshipped,user),'confirmed':'on'}).status_code==302
        assert completed_order_ids(plan)=={order.pk,unshipped.pk}
        transaction.set_rollback(True)
    print('PASS: self-service completion before/after shipping, visible review, staff/CSRF/stale/source/replay protection, retained demand and no fabricated packing/stock/results.')
