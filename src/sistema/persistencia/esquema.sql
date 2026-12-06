-- Notas de recorrida recibidas. La clave primaria deduplica las entregas repetidas del broker (QoS 1).
CREATE TABLE IF NOT EXISTS nota (
    nota_id       text PRIMARY KEY,
    ts            timestamptz NOT NULL,
    recorrida_id  text,
    audio_url     text,
    fotos         jsonb NOT NULL DEFAULT '[]',
    recibida_en   timestamptz NOT NULL DEFAULT now(),
    transcripcion text,
    estado        text NOT NULL DEFAULT 'recibida' CHECK (estado IN ('recibida', 'transcripta'))
);

-- Respuestas del operador en la tablet, también deduplicadas.
CREATE TABLE IF NOT EXISTS respuesta (
    id          text PRIMARY KEY,
    mensaje_id  text NOT NULL,
    ts          timestamptz NOT NULL,
    texto       text NOT NULL,
    recibida_en timestamptz NOT NULL DEFAULT now()
);

-- Estado del diálogo con el operador por nota (sobrevive a un reinicio del agente).
CREATE TABLE IF NOT EXISTS dialogo (
    nota_id     text PRIMARY KEY REFERENCES nota (nota_id) ON DELETE CASCADE,
    estado      jsonb NOT NULL,
    actualizado timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS mensaje_nota (
    mensaje_id text PRIMARY KEY,
    nota_id    text NOT NULL REFERENCES nota (nota_id) ON DELETE CASCADE
);
ALTER TABLE mensaje_nota ADD COLUMN IF NOT EXISTS creado timestamptz NOT NULL DEFAULT now();

-- Consumo por nota y carril (pasos, tokens, milisegundos, motivo de corte). Ver control/presupuesto.py.
CREATE TABLE IF NOT EXISTS consumo (
    id         bigserial PRIMARY KEY,
    nota_id    text NOT NULL REFERENCES nota (nota_id) ON DELETE CASCADE,
    carril     text NOT NULL,
    pasos      integer NOT NULL,
    tokens_in  integer NOT NULL DEFAULT 0,
    tokens_out integer NOT NULL DEFAULT 0,
    ms         integer NOT NULL,
    corte      text,
    ts         timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS consumo_nota ON consumo (nota_id);

-- Fotos de las notas: descargadas a un volumen con su sha256, o pendientes con la URL guardada. Ver fotos.py.
CREATE TABLE IF NOT EXISTS foto (
    url          text PRIMARY KEY,
    nota_id      text NOT NULL REFERENCES nota (nota_id) ON DELETE CASCADE,
    estado       text NOT NULL DEFAULT 'pendiente' CHECK (estado IN ('pendiente', 'descargada')),
    sha256       text,
    ruta         text,
    bytes        integer,
    intentos     integer NOT NULL DEFAULT 0,
    ultimo_error text,
    creado       timestamptz NOT NULL DEFAULT now(),
    actualizado  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS foto_pendientes ON foto (estado) WHERE estado <> 'descargada';

-- Cola de salida (intención -> publicación -> marca). Ver persistencia/salida.py.
CREATE TABLE IF NOT EXISTS salida (
    id        text PRIMARY KEY,
    topico    text NOT NULL,
    payload   jsonb NOT NULL,
    estado    text NOT NULL DEFAULT 'a_publicar' CHECK (estado IN ('a_publicar', 'publicada', 'invalida')),
    creado    timestamptz NOT NULL DEFAULT now(),
    publicado timestamptz
);
CREATE INDEX IF NOT EXISTS salida_pendientes ON salida (estado) WHERE estado <> 'publicada';

-- Números de Habilita secuenciales por año e idempotentes por orden.
CREATE TABLE IF NOT EXISTS habilita_secuencia (
    anio   smallint PRIMARY KEY CHECK (anio BETWEEN 1000 AND 9999),
    ultimo integer NOT NULL CHECK (ultimo BETWEEN 0 AND 9999)
);
CREATE TABLE IF NOT EXISTS habilita_orden (
    orden_id  text PRIMARY KEY,
    anio      smallint NOT NULL REFERENCES habilita_secuencia (anio),
    secuencia integer NOT NULL CHECK (secuencia BETWEEN 1 AND 9999),
    numero    text NOT NULL UNIQUE,
    creado    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (anio, secuencia),
    CHECK (numero = 'HAB-' || anio::text || '-' || lpad(secuencia::text, 4, '0'))
);

-- Órdenes de mantenimiento persistidas para deduplicar órdenes abiertas tras reinicios.
CREATE TABLE IF NOT EXISTS orden_workflow (
    orden_id    text PRIMARY KEY,
    equipo      text NOT NULL,
    tareas      jsonb NOT NULL,
    estado      text NOT NULL CHECK (
        estado IN (
            'Borrador',
            'PendienteAprobacion',
            'Aprobada',
            'Rechazada',
            'Ejecutada',
            'Ejecucion',
            'Observada',
            'Cerrada',
            'Certificada'
        )
    ),
    actualizado timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS orden_workflow_abiertas
    ON orden_workflow (equipo)
    WHERE estado NOT IN ('Rechazada', 'Cerrada', 'Certificada');

-- Cola de sincronización FIFO persistida para operación sin enlace (Entrega 3).
CREATE TABLE IF NOT EXISTS cola_sincronizacion (
    id                 bigserial PRIMARY KEY,
    clave_idempotencia text NOT NULL UNIQUE,
    tipo               text NOT NULL,
    payload            jsonb NOT NULL DEFAULT '{}'::jsonb,
    estado             text NOT NULL DEFAULT 'pendiente' CHECK (estado IN ('pendiente', 'sincronizada')),
    intentos           integer NOT NULL DEFAULT 0,
    ultimo_error       text,
    creado             timestamptz NOT NULL DEFAULT now(),
    sincronizado       timestamptz
);
CREATE INDEX IF NOT EXISTS cola_sincronizacion_pendientes
    ON cola_sincronizacion (id)
    WHERE estado = 'pendiente';

-- Registro persistido y consultable de cada decisión de modelos y reglas (Entrega 3).
CREATE TABLE IF NOT EXISTS registro_decision (
    id             bigserial PRIMARY KEY,
    ts             timestamptz NOT NULL DEFAULT now(),
    correlation_id text NOT NULL,
    tarea          text NOT NULL,
    destino        text NOT NULL,
    modelo         text NOT NULL,
    tools          jsonb NOT NULL DEFAULT '[]'::jsonb,
    tokens_in      integer NOT NULL DEFAULT 0,
    tokens_out     integer NOT NULL DEFAULT 0,
    tokens_cached  integer NOT NULL DEFAULT 0,
    costo_usd      numeric(12, 8) NOT NULL DEFAULT 0,
    ms             integer NOT NULL DEFAULT 0,
    cache_hit      boolean NOT NULL DEFAULT false,
    resultado      jsonb NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS registro_decision_corr
    ON registro_decision (correlation_id, ts);

-- Migraciones idempotentes para volúmenes creados antes de incorporar FK/CHECK.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'nota_estado_check') THEN
        ALTER TABLE nota ADD CONSTRAINT nota_estado_check CHECK (estado IN ('recibida', 'transcripta'));
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'foto_estado_check') THEN
        ALTER TABLE foto ADD CONSTRAINT foto_estado_check CHECK (estado IN ('pendiente', 'descargada'));
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'salida_estado_check') THEN
        ALTER TABLE salida ADD CONSTRAINT salida_estado_check
            CHECK (estado IN ('a_publicar', 'publicada', 'invalida'));
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'cola_sincronizacion_estado_check') THEN
        ALTER TABLE cola_sincronizacion ADD CONSTRAINT cola_sincronizacion_estado_check
            CHECK (estado IN ('pendiente', 'sincronizada'));
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'orden_workflow_estado_check') THEN
        ALTER TABLE orden_workflow ADD CONSTRAINT orden_workflow_estado_check CHECK (
            estado IN (
                'Borrador', 'PendienteAprobacion', 'Aprobada', 'Rechazada',
                'Ejecutada', 'Ejecucion', 'Observada', 'Cerrada', 'Certificada'
            )
        );
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'dialogo_nota_id_fkey') THEN
        ALTER TABLE dialogo ADD CONSTRAINT dialogo_nota_id_fkey
            FOREIGN KEY (nota_id) REFERENCES nota (nota_id) ON DELETE CASCADE;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'mensaje_nota_nota_id_fkey') THEN
        ALTER TABLE mensaje_nota ADD CONSTRAINT mensaje_nota_nota_id_fkey
            FOREIGN KEY (nota_id) REFERENCES nota (nota_id) ON DELETE CASCADE;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'foto_nota_id_fkey') THEN
        ALTER TABLE foto ADD CONSTRAINT foto_nota_id_fkey
            FOREIGN KEY (nota_id) REFERENCES nota (nota_id) ON DELETE CASCADE;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'consumo_nota_id_fkey') THEN
        ALTER TABLE consumo ADD CONSTRAINT consumo_nota_id_fkey
            FOREIGN KEY (nota_id) REFERENCES nota (nota_id) ON DELETE CASCADE;
    END IF;
END $$;
