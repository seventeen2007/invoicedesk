'use strict';
(() => {
  const lines=document.querySelector('#lines'), add=document.querySelector('#add-line'), tpl=document.querySelector('#line-template');
  if(lines && add && tpl) {
    function refresh() {
      const rows=[...lines.querySelectorAll('.line')];
      let total=0n;
      for(const row of rows) {
        const q=row.querySelector('[name="quantity"]').value, p=row.querySelector('[name="unit_price"]').value;
        if(/^\d{1,5}$/.test(q) && /^\d{1,10}$/.test(p)) total+=BigInt(q)*BigInt(p);
        row.querySelector('.remove').disabled=rows.length===1;
      }
      document.querySelector('#estimate').textContent='Rp '+total.toLocaleString('id-ID');
      add.disabled=rows.length>=30;
    }
    add.addEventListener('click',()=>{if(lines.children.length<30){const node=tpl.content.cloneNode(true);lines.append(node);refresh();lines.lastElementChild.querySelector('input').focus();}});
    lines.addEventListener('click',e=>{if(e.target.classList.contains('remove')&&lines.children.length>1){e.target.closest('.line').remove();refresh();}});
    lines.addEventListener('input',refresh);refresh();
  }
  document.querySelector('#print-document')?.addEventListener('click',()=>window.print());
})();
