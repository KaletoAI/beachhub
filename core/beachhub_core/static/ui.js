// Kleine Hilfen für alle Seiten der Verwaltung. Ohne JavaScript funktioniert alles weiter.
document.addEventListener("DOMContentLoaded", function () {
  // Rückfrage vor folgenreichen Aktionen: <form data-bestaetigen="…">.
  // Danach die Schaltfläche sperren, damit ein Doppelklick nicht zweimal bucht.
  document.addEventListener("submit", function (ereignis) {
    var form = ereignis.target;
    if (form.method !== "post") {
      return;
    }
    if (form.dataset.gesendet) {
      ereignis.preventDefault();
      return;
    }
    if (form.dataset.bestaetigen && !window.confirm(form.dataset.bestaetigen)) {
      ereignis.preventDefault();
      return;
    }
    form.dataset.gesendet = "1";
    // Falls der Seitenwechsel ausbleibt (abgebrochen, Netz weg), wieder freigeben.
    window.setTimeout(function () {
      delete form.dataset.gesendet;
    }, 15000);
  });
  // Zurück-Taste: Der Browser zeigt die alte Seite samt Sperre aus dem Zwischenspeicher.
  window.addEventListener("pageshow", function () {
    document.querySelectorAll("form[data-gesendet]").forEach(function (form) {
      delete form.dataset.gesendet;
    });
  });
  // Lange Auswahllisten durchsuchen: <select data-suche="Kunde suchen">.
  document.querySelectorAll("select[data-suche]").forEach(function (auswahl) {
    var alle = Array.from(auswahl.options);
    if (alle.length < 9) {
      return;
    }
    var feld = document.createElement("input");
    feld.type = "search";
    feld.placeholder = auswahl.dataset.suche;
    feld.setAttribute("aria-label", auswahl.dataset.suche);
    feld.addEventListener("input", function () {
      var text = feld.value.trim().toLowerCase();
      var gewaehlt = auswahl.value;
      var treffer = alle.filter(function (o) {
        return !o.value || o.value === gewaehlt || o.text.toLowerCase().includes(text);
      });
      auswahl.replaceChildren.apply(auswahl, treffer);
      auswahl.value = gewaehlt;
      if (text && !gewaehlt && treffer.length === 2) {
        auswahl.value = treffer[1].value;
      }
    });
    feld.addEventListener("keydown", function (ereignis) {
      if (ereignis.key === "Enter") {
        ereignis.preventDefault();
      }
    });
    auswahl.parentNode.insertBefore(feld, auswahl);
  });
});
