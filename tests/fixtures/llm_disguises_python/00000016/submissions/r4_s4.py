def comparar():
    s1 = input()
    s2 = input()
    resultado = None
    idx = 0
    max_len = max(len(s1), len(s2))
    while idx < max_len:
        if idx >= len(s1) or idx >= len(s2):
            resultado = 'Nenhum'
            break
        if s1[idx] != s2[idx]:
            resultado = f'{s1[idx]}{s2[idx]}'
            break
        idx += 1
    if resultado is None:
        print('Nenhum')
    else:
        print(resultado)
if __name__ == '__main__':
    comparar()
