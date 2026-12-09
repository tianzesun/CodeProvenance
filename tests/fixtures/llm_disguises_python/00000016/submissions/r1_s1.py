def main():
    s = input()
    t = input()
    for a, b in zip(s, t):
        if a != b:
            print(a + b)
            return
    print('Nenhum')
if __name__ == '__main__':
    main()
