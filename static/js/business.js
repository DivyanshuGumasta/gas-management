(function () {
  const form = document.getElementById('biz-form');
  const error = document.getElementById('biz-error');
  const fields = ['name','gstin','pan','address','state_code','phone','email','bank_name','bank_account','bank_ifsc','terms','invoice_prefix'];
  const assetUi = {
    'upi-qr': { file: 'biz-qr-file', preview: 'biz-qr-preview', upload: 'biz-qr-upload', remove: 'biz-qr-remove' },
    'signature': { file: 'biz-signature-file', preview: 'biz-signature-preview', upload: 'biz-signature-upload', remove: 'biz-signature-remove' }
  };
  function $(id) { return document.getElementById(id); }
  function show(message) { error.hidden = !message; error.querySelector('span').textContent = message || ''; }
  function renderAsset(kind, available) {
    const ui = assetUi[kind];
    const preview = $(ui.preview);
    preview.hidden = !available;
    preview.removeAttribute('src');
    if (available) preview.src = '/api/business/assets/' + kind + '?v=' + Date.now();
    $(ui.remove).hidden = !available;
    $(ui.upload).disabled = !$(ui.file).files.length;
  }
  async function load() {
    try {
      const [data, states] = await Promise.all([Api.get('/api/business'), Api.get('/api/states')]);
      form.elements.state_code.innerHTML = '<option value="">Choose state</option>' + states.map((r) => '<option value="' + r.code + '">' + r.name + ' (' + r.code + ')</option>').join('');
      fields.forEach((key) => { if (form.elements[key]) form.elements[key].value = data[key] || (key === 'invoice_prefix' ? 'S' : ''); });
      renderAsset('upi-qr', !!data.has_upi_qr);
      renderAsset('signature', !!data.has_signature);
    } catch (e) { show('Could not load invoice settings. ' + e.message); }
  }
  form.addEventListener('submit', async (event) => {
    event.preventDefault(); show('');
    const payload = {};
    fields.forEach((key) => { payload[key] = form.elements[key].value.trim(); });
    payload.pan = (payload.pan || '').toUpperCase();
    payload.gstin = (payload.gstin || '').toUpperCase();
    const button = form.querySelector('[type="submit"]'); button.disabled = true;
    try { await Api.put('/api/business', payload); Cust.toast('Invoice settings saved'); }
    catch (e) { show(e.message || 'Could not save invoice settings.'); }
    finally { button.disabled = false; }
  });
  Object.entries(assetUi).forEach(([kind, ui]) => {
    $(ui.file).addEventListener('change', () => { $(ui.upload).disabled = !$(ui.file).files.length; });
    $(ui.upload).addEventListener('click', async () => {
      const file = $(ui.file).files[0];
      if (!file) { show('Choose a PNG or JPG image first.'); return; }
      const button = $(ui.upload); button.disabled = true; show('');
      const data = new FormData(); data.append('image', file);
      try {
        await Api.postForm('/api/business/assets/' + kind, data);
        $(ui.file).value = '';
        renderAsset(kind, true);
        Cust.toast(kind === 'signature' ? 'Digital signature uploaded' : 'UPI QR uploaded');
      } catch (e) { show(e.message || 'Could not upload invoice image.'); }
      finally { button.disabled = !$(ui.file).files.length; }
    });
    $(ui.remove).addEventListener('click', async () => {
      const button = $(ui.remove); button.disabled = true; show('');
      try {
        await Api.del('/api/business/assets/' + kind);
        renderAsset(kind, false);
        Cust.toast(kind === 'signature' ? 'Digital signature removed from new invoices' : 'UPI QR removed from new invoices');
      } catch (e) { show(e.message || 'Could not remove invoice image.'); }
      finally { button.disabled = false; }
    });
  });
  load();
})();
