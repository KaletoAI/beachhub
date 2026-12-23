// Belegungsplan: Die gewählte Woche gilt sofort. Bei den Feldern bleibt es beim Knopf
// „Anzeigen“, damit sich mehrere Häkchen setzen lassen, ohne dass die Seite dazwischen neu lädt.
document.addEventListener("DOMContentLoaded", function () {
  var form = document.getElementById("belegung-feld-form");
  if (!form) {
    return;
  }
  form.elements.woche.addEventListener("change", function () {
    // Beim Tippen meldet das Feld auch halbe Jahreszahlen wie 0002.
    if (this.value > "2000") {
      form.submit();
    }
  });
});
