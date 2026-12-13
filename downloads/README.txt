build.ps1 on Windows copies dist\PyExam-Setup.exe here automatically.

Deploy to Linux:
  scp downloads/PyExam-Setup.exe user@server:~/projects/Python_Exam/downloads/

Or rsync the whole project after build. The server also uses dist/PyExam-Setup.exe if downloads/ is empty.

Download link: https://YOUR-SERVER/api/download/pyexam-setup.exe