"""Print defaults avoid duplicate labels while keeping explicit reprints available."""
import io,hashlib
from PIL import Image
from django.db import transaction
from django.utils import timezone
from portal.models import Coffee,RoastPlan,IncomingOrderLine,LabelArtwork,PackingProgress
from portal.planning import group_for

def run_label_print_defaults_checks(client,user):
    with transaction.atomic():
        coffee=Coffee.objects.create(name='Fictional print defaults',standard_roast='Medium')
        plan=RoastPlan.objects.create(created_by=user)
        group=group_for(plan,{'coffee':coffee,'roast_level':'Medium'})
        raw=io.BytesIO();Image.new('RGB',(30,40),'green').save(raw,format='PNG');raw=raw.getvalue()
        for size in (12,16):
            LabelArtwork.objects.create(coffee=coffee,size_oz=size,roast_level='Medium',per_sheet=4,
                image_data=raw,image_format='PNG',source_name='fictional-print-defaults.png',active=True,
                width=30,height=40,sha256=hashlib.sha256(raw).hexdigest(),uploaded_by=user)
        def line(packs):return IncomingOrderLine.objects.create(group=group,product_coffee=coffee,
            finished_oz=sum(p['size_oz']*p['bags'] for p in packs),grind='whole',packaging=packs)
        fresh=line([{'size_oz':12,'bags':1,'per_sheet':4}])
        labeled=line([{'size_oz':12,'bags':1,'per_sheet':4},{'size_oz':16,'bags':1,'per_sheet':4}])
        bagged=line([{'size_oz':12,'bags':1,'per_sheet':4}]);sealed=line([{'size_oz':12,'bags':1,'per_sheet':4}])
        progress=PackingProgress.objects.create(line=labeled,labeled_at=timezone.now())
        PackingProgress.objects.create(line=bagged,bagged_at=timezone.now())
        PackingProgress.objects.create(line=sealed,sealed_at=timezone.now())
        before=list(IncomingOrderLine.objects.filter(group=group).order_by('pk').values())
        packing_before=list(PackingProgress.objects.filter(line__group=group).order_by('pk').values())
        url=f'/labels/?plan={plan.pk}';page=client.get(url);assert page.status_code==200
        assert page.context['form']['selected'].value()==[f'{fresh.pk}-0']
        rows={r['key']:r for r in page.context['rows']}
        assert all(not r['issue'] for r in rows.values()) and not rows[f'{labeled.pk}-0']['selected'] and not rows[f'{labeled.pk}-1']['selected']
        form=page.context['form'];data={n:form[n].value() for n in ('revision','queue_token','layout','start_slot','left','top','width','height','gap_x','gap_y','offset_x','offset_y')}
        data.update(plan=plan.pk,selected=[f'{labeled.pk}-0'],checked='on',action='preview',fill_subscriptions='',fill_bestsellers='')
        response=client.post(url,data);assert response.status_code==200 and response['Content-Type']=='application/pdf'
        assert list(IncomingOrderLine.objects.filter(group=group).order_by('pk').values())==before
        assert list(PackingProgress.objects.filter(line__group=group).order_by('pk').values())==packing_before
        progress.labeled_at=None;progress.save(update_fields=['labeled_at'])
        selected=client.get(url).context['form']['selected'].value()
        assert f'{labeled.pk}-0' in selected and f'{labeled.pk}-1' in selected
        transaction.set_rollback(True)
    print('PASS: labeled/bagged/sealed allocations start unchecked, including mixed packs; explicit reprints preserve orders and checklists.')
