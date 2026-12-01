"""usuarios y vinculación de Telegram."""
from __future__ import annotations

from app.repositories.base import Repositorio, ejecutar, exigir_filas, filas


class RepositorioCuenta(Repositorio):
    def mi_usuario(self) -> dict | None:
        resultado = filas(ejecutar(lambda: self.db.table("usuarios")
                                   .select("id, correo, nombre, rol, telegram_chat_id, telegram_vinculado_en")
                                   .eq("id", self.usuario_id).limit(1).execute()))
        return resultado[0] if resultado else None

    def cambiar_nombre(self, nombre: str) -> None:
        exigir_filas(ejecutar(lambda: self.db.table("usuarios").update({"nombre": nombre})
                              .eq("id", self.usuario_id).execute()))

    # ------------------------------------------------------------- Telegram
    def generar_codigo_telegram(self) -> dict:
        """RPC de la migración 20261104000000_telegram_envio.sql. Devuelve {codigo, expira_en}."""
        respuesta = ejecutar(lambda: self.db.rpc("generar_codigo_telegram", {}).execute())
        datos = respuesta.data
        if isinstance(datos, list):
            datos = datos[0] if datos else {}
        return datos or {}

    def desvincular_telegram(self) -> None:
        ejecutar(lambda: self.db.rpc("desvincular_telegram", {}).execute())
