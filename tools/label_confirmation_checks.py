"""Synthetic order/artwork-scoped print exceptions never alter production."""
import hashlib,io
from decimal import Decimal
from PIL import Image
from django.db import transaction
from portal.models import Coffee,RoastPlan,IncomingOrderLine,LabelArtwork,PlanEvent
from portal.planning import group_for
from portal.label_sheets import order_labels,standard_artwork_token

def run_label_confirmation_checks(client,user):
    with transaction.atomic():
        coffee=Coffee.objects.create(name='Fictional confirmed origin',standard_roast='Dark')
        blend=Coffee.objects.create(name='Fictional confirmed blend',kind='blend',standard_roast='Dark')
        plan=RoastPlan.objects.create(created_by=user)
        raw=io.BytesIO();Image.new('RGB',(30,40),'red').save(raw,format='PNG');raw=raw.getvalue()
        def art(c,size,roast,layout,events=()):
            return LabelArtwork.objects.create(coffee=c,size_oz=size,roast_level=roast,per_sheet=layout,
                image_data=raw,image_format='PNG',source_name='fictional-confirmation.png',active=True,
                width=30,height=40,sha256=hashlib.sha256(raw).hexdigest(),uploaded_by=user,events=list(events))
        origin_art=art(coffee,12,'Medium',4)
        frac_art=art(blend,Decimal('2.5'),'Dark',8,[{'printed_grind':'ground'}])
        def line(c,size,grind,layout):
            return IncomingOrderLine.objects.create(group=group_for(plan,{'coffee':c,'roast_level':'Dark'}),
                product_coffee=c,finished_oz=size,grind=grind,packaging=[{'size_oz':str(size),'bags':1,'per_sheet':layout}])
        origin=line(coffee,12,'whole',4);frac=line(blend,Decimal('2.5'),'whole',8)
        unrelated=line(coffee,12,'whole',4);unknown=line(coffee,12,'unknown',4)
        initial={r['key']:r for r in order_labels(plan)}
        assert all(initial[f'{x.pk}-0']['issue'] for x in (origin,frac,unrelated,unknown))
        assert initial[f'{frac.pk}-0']['standard_art']['ground_only']
        approved=[]
        for x,a in [(origin,origin_art),(frac,frac_art)]:
            approved.append({'key':f'{x.pk}-0','line_token':standard_artwork_token(x),'artwork_id':str(a.pk),'artwork_sha256':a.sha256})
        # A valid-looking approval for an unknown grind still cannot enable it.
        approved.append({'key':f'{unknown.pk}-0','line_token':standard_artwork_token(unknown),'artwork_id':str(origin_art.pk),'artwork_sha256':origin_art.sha256})
        PlanEvent.objects.create(plan=plan,actor=user,action='label_art_confirm',details={'rows':approved,'reason':'Synthetic explicit standard-artwork confirmation'})
        ready={r['key']:r for r in order_labels(plan)}
        for x in (origin,frac):
            assert not ready[f'{x.pk}-0']['issue'] and ready[f'{x.pk}-0']['confirmed_standard_art']
        assert ready[f'{unrelated.pk}-0']['issue'] and ready[f'{unknown.pk}-0']['issue']
        before=list(IncomingOrderLine.objects.filter(pk__in=[origin.pk,frac.pk]).order_by('pk').values())
        url=f'/labels/?plan={plan.pk}';page=client.get(url)
        assert page.status_code==200 and b'Standard label confirmed' in page.content and b'Artwork says Ground.' in page.content
        form=page.context['form'];data={n:form[n].value() for n in ('revision','queue_token','layout','start_slot','left','top','width','height','gap_x','gap_y','offset_x','offset_y')}
        data.update(plan=plan.pk,selected=[f'{origin.pk}-0'],checked='on',action='preview',fill_subscriptions='',fill_bestsellers='')
        assert client.post(url,data)['Content-Type']=='application/pdf'
        assert list(IncomingOrderLine.objects.filter(pk__in=[origin.pk,frac.pk]).order_by('pk').values())==before
        plan.version+=1;plan.save(update_fields=['version'])
        assert next(r for r in order_labels(plan) if r['key']==f'{origin.pk}-0')['confirmed_standard_art']
        frac.grind='regular';frac.save(update_fields=['grind'])
        assert not next(r for r in order_labels(plan) if r['key']==f'{frac.pk}-0')['confirmed_standard_art']
        origin.packaging=[{'size_oz':'6','bags':2,'per_sheet':4}];origin.save(update_fields=['packaging'])
        assert next(r for r in order_labels(plan) if r['key']==f'{origin.pk}-0')['issue']
        origin.packaging=[{'size_oz':'12','bags':1,'per_sheet':4}];origin.save(update_fields=['packaging'])
        origin_art.sha256='0'*64;origin_art.save(update_fields=['sha256'])
        assert next(r for r in order_labels(plan) if r['key']==f'{origin.pk}-0')['issue']
        transaction.set_rollback(True)
    print('PASS: line/artwork confirmations retain production choices and expire on packing, grind or image changes.')
