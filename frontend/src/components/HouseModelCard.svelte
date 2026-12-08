<script lang="ts">
  import { formatNumber, maybe, moment, signed } from '../lib/format';
  import { WEATHER_SOURCE_LABELS } from '../lib/texts';
  import type { CopModel, HemsStatus } from '../lib/types';

  let { status }: { status: HemsStatus } = $props();

  // As the backend draws the line (hems/house_model.py, CopModel.at): flat beyond 2 K outside the learned days'
  // outdoor temperatures, never outside 1.5 … 7.
  const COP_LOWEST = 1.5;
  const COP_HIGHEST = 7.0;
  const COP_EXTEND_K = 2;

  function copAt(cop: CopModel, outdoorC: number): number {
    let at = outdoorC;
    if (cop.low_c !== null) {
      at = Math.max(cop.low_c - COP_EXTEND_K, at);
    }
    if (cop.high_c !== null) {
      at = Math.min(cop.high_c + COP_EXTEND_K, at);
    }
    return Math.min(COP_HIGHEST, Math.max(COP_LOWEST, cop.a + cop.b * at));
  }

  const house = $derived(status.house);
  const forecast = $derived(status.forecast);

  const learnedText = $derived.by(() => {
    if (!house) {
      return '';
    }
    if (!house.learned) {
      return 'Startwert aus der Heizlast, noch nichts gelernt';
    }
    const parts = [`gelernt aus ${house.days} Heiztagen`];
    if (house.r2 !== null) {
      parts.push(`R² ${formatNumber(house.r2, 2)}`);
    }
    if (house.spread_kwh !== null) {
      parts.push(`Streuung ±${formatNumber(house.spread_kwh, 1)} kWh je Tag`);
    }
    return parts.join(', ');
  });

  const copRange = $derived.by(() => {
    const cop = house?.cop;
    if (!cop) {
      return '';
    }
    const range =
      cop.low_c !== null && cop.high_c !== null
        ? `, gelernt zwischen ${formatNumber(cop.low_c, 0)} und ${formatNumber(cop.high_c, 0)} °C`
        : '';
    return `aus ${cop.days} Tagen${range}`;
  });

  const dayFormat = new Intl.DateTimeFormat('de-DE', { weekday: 'short', day: '2-digit', month: '2-digit' });

  function dayLabel(day: string): string {
    const at = new Date(`${day}T12:00:00`);
    const now = new Date();
    const today = new Date(now.getFullYear(), now.getMonth(), now.getDate(), 12);
    const ahead = Math.round((at.getTime() - today.getTime()) / 86_400_000);
    if (ahead === 0) {
      return 'Heute';
    }
    if (ahead === 1) {
      return 'Morgen';
    }
    if (ahead === 2) {
      return 'Übermorgen';
    }
    return dayFormat.format(at);
  }
</script>

<section class="card" aria-labelledby="house-title">
  <h3 id="house-title">Hausmodell und Prognose</h3>

  <dl class="model">
    <div>
      <dt>Wärmeverlust</dt>
      {#if house}
        <dd>
          <span class="value">{formatNumber(house.loss_w_per_k, 0)} W/K</span>
          <span class="sub">{learnedText}</span>
        </dd>
      {:else}
        <dd>
          <span class="sub">
            Noch kein Hausmodell: Gelernt ist noch nichts, und für den Startwert fehlen Heizlast oder
            Normaußentemperatur (Einstellungen → Energiemanagement).
          </span>
        </dd>
      {/if}
    </div>
    {#if house}
      <div>
        <dt>Fremdwärme</dt>
        <dd>
          <span class="value">{formatNumber(house.gains_w, 0)} W</span>
          <span class="sub">Personen und Geräte; senkt den Bedarf</span>
        </dd>
      </div>
      {#if house.sun_m2 !== null}
        <div>
          <dt>Sonne</dt>
          <dd>
            <span class="value">{formatNumber(house.sun_m2, 1)} m²</span>
            <span class="sub">wirksame Fensterfläche</span>
          </dd>
        </div>
      {/if}
      <div>
        <dt>Verzögerung</dt>
        <dd>
          {#if house.lag_h !== null}
            <span class="value">{formatNumber(house.lag_h, 0)} h</span>
            <span class="sub">so viel später folgt der Wärmebedarf dem Wetter</span>
          {:else}
            <span class="sub">noch nicht gelernt</span>
          {/if}
        </dd>
      </div>
      <div>
        <dt>Arbeitszahl</dt>
        <dd>
          {#if house.cop}
            <span class="value">
              {formatNumber(copAt(house.cop, 0), 1)} bei 0 °C · {formatNumber(copAt(house.cop, 10), 1)} bei 10 °C
            </span>
            <span class="sub">{copRange}</span>
          {:else}
            <span class="sub">noch nicht gelernt</span>
          {/if}
        </dd>
      </div>
    {/if}
    <div>
      <dt>Statistik</dt>
      <dd>
        <span class="value">{status.statistics_days} Tage</span>
        <span class="sub">aus Home Assistant</span>
      </dd>
    </div>
  </dl>

  <h4>Bedarf je Tag laut Plan</h4>
  {#if status.demand.length === 0}
    <p class="hint">Noch kein Bedarf: Es fehlen Plan oder Hausmodell.</p>
  {:else}
    <table>
      <caption class="sr-only">Bedarf je Tag laut Plan</caption>
      <thead>
        <tr><th scope="col">Tag</th><th scope="col">Wärme</th><th scope="col">Strom</th><th scope="col">außen</th></tr>
      </thead>
      <tbody>
        {#each status.demand as day (day.day)}
          <tr>
            <th scope="row">{dayLabel(day.day)}</th>
            <td>{formatNumber(day.heat_kwh, 1)} kWh</td>
            <td>{maybe(day.electricity_kwh, 1, 'kWh')}</td>
            <td>{maybe(day.outdoor_c, 1, '°C')}</td>
          </tr>
        {/each}
      </tbody>
    </table>
    <p class="hint">Heute ab der laufenden Stunde; der letzte Tag nur, soweit der Plan reicht (48 Stunden).</p>
  {/if}

  <h4>Wetterprognose</h4>
  <dl class="model">
    <div>
      <dt>Quelle</dt>
      <dd>
        {#if forecast.source}
          <span class="value">{WEATHER_SOURCE_LABELS[forecast.source]}</span>
          <span class="sub">
            {#if forecast.fetched_at}abgerufen {moment(forecast.fetched_at)} Uhr ·{/if}
            {forecast.calibrated ? 'am Außenfühler der Wärmepumpe geeicht' : 'noch nicht geeicht'}
          </span>
        {:else}
          <span class="sub">keine Prognose</span>
        {/if}
      </dd>
    </div>
    <div>
      <dt>Treffsicherheit</dt>
      <dd>
        {#if forecast.check}
          <span class="value">±{formatNumber(forecast.check.mean_abs_error_k, 1)} K im Mittel</span>
          <span class="sub">
            Vortagesprognose über {forecast.check.hours} Stunden; Tendenz {signed(forecast.check.bias_k)} K (+ heißt wärmer
            als vorhergesagt)
          </span>
        {:else}
          <span class="sub">noch zu wenig Tage für den Vergleich</span>
        {/if}
      </dd>
    </div>
  </dl>
</section>

<style>
  .card h3 {
    font-size: 18px;
    font-weight: 600;
  }

  h4 {
    margin: 4px 0 0;
    font-size: 15px;
    font-weight: 600;
  }

  dl.model {
    margin: 0;
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(220px, 1fr));
    gap: 12px 24px;
  }

  dl.model > div {
    display: flex;
    flex-direction: column;
    gap: 2px;
    min-width: 0;
  }

  dt {
    font-size: 13px;
    color: var(--text-secondary);
  }

  dd {
    margin: 0;
    display: flex;
    flex-direction: column;
    gap: 2px;
  }

  .value {
    font-size: 16px;
    font-weight: 500;
  }

  .sub {
    font-size: 13px;
    color: var(--text-secondary);
  }

  table {
    width: 100%;
    max-width: 480px;
    border-collapse: collapse;
    font-size: 14px;
  }

  th,
  td {
    padding: 6px 4px;
    text-align: right;
    border-bottom: 1px solid var(--divider);
    white-space: nowrap;
  }

  th:first-child {
    text-align: left;
    font-weight: 500;
  }

  thead th {
    font-size: 12px;
    font-weight: 500;
    color: var(--text-secondary);
  }
</style>
