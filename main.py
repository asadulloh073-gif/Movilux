import asyncio

from aiogram import Bot, Dispatcher, types from aiogram.filters import CommandStart

TOKEN =

"9230383116:AAHRrjRXDARNCMAd9KqxOuVM_m0dXU5n-n8"

bot = Bot(token=TOKEN)

dp = Dispatcher()

@dp.message(CommandStart())

async def cmd\_start(message: types.Message):

await message.answer("Salom! Botingiz

muvaffaqiyatli ishga tushdi.")

async def main():

await dp.start\_polling(bot)

if **name** == "**main**":

asyncio.run(main())